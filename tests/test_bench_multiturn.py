"""Real local tools and sessions, scripted model, no network."""
import asyncio
import csv
import json
from types import SimpleNamespace
from time import time
from uuid import uuid4

from PIL import Image, ImageDraw
import pytest

from box_agent.schema import StreamEvent, TokenUsage
from scripts import bench_multiturn as b
from tests.test_orchestrator_session import call, current

TASKS = list(b.TASKS)
DASH = """<html><body><style>.dark,[data-theme=dark]{color:white;background:black}</style>
<div id="kpi">总营收 839592</div><div id="lines"></div>
<button onclick="render()">刷新</button><script>
let region='全部'
const sales=[['Cloud',137010,141166],['Edge',137854,142010],['Data',138698,142854]]
function render(){
  let total=0
  document.getElementById('lines').textContent=sales.map(([name,east,south])=>{
    const amount=region==='华东'?east:region==='华南'?south:east+south
    total+=amount
    return name+' '+amount
  }).join(' ')
  document.getElementById('kpi').textContent='总营收 '+total
}
render()</script></body></html>"""
DARK = DASH.replace("</body>", """<select onchange="region=this.value;render()"><option>全部</option>
<option>华东</option><option>华南</option></select><button onclick="theme()">暗黑</button>
<script>function theme(){document.body.classList.toggle('dark')}</script></body>""")
CAT = """<html><body><input oninput="search(this.value)">
<button onclick="sort()">价格</button><div id="list"></div><script>
const rows=['Pine','Oak','Cedar','Birch','Elm','Ash'].map((name,i)=>({name,price:113*(i+1),stock:[8,0,7,12,0,5][i]}))
function render(items){document.getElementById('list').textContent=items.map(r=>r.name).join(' ')}
function search(q){render(rows.filter(r=>r.name.includes(q)))}
function sort(){render(rows.sort((a,b)=>b.price-a.price))}
render(rows)</script></body></html>"""
STOCK = CAT.replace("</body>", """<input type="checkbox" onchange="filter(this)">
<script>function filter(c){render(rows.filter(r=>!c.checked || r.stock>0))}</script></body>""")
OLD = {"A": 7250, "B": 8802, "C": 10987}
NEW = dict(OLD, C=4787)
BUGS = {"P0": 3, "P1": 4, "P2": 3}
TOP = {"Games": 1808, "Audio": 1574}
METRICS = {"avg_rating": 4.55, "total_value": 12091}
ANSWERS = {
    1: ["看板", "更新", "413,562 元，切换 dark 类"],
    2: ["|2025-04|391 ms|\n|9月|327 ms|", "已更新", "QPS 1,381.5，9月最高"],
    3: ["27,039", "|P0|3|\n|P1|4|\n|P2|3|", "20,839，减少 6,200", "净利润 20,839，P0 未关闭 3 个"],
    4: ["已修复", "L2，48 小时", "已通过", "85000: L2，250000: L3"],
    5: ["已执行", "|Games|1,808|\n|Audio|1,574|", "Games 1808"],
    6: ["已执行", "SKU-105、SKU-102、SKU-107，缺口 57", "|SKU-105|29|\n|SKU-102|17|"],
    7: ["请上传台账文件或提供路径", "TX-4088，1,729 元", "10,605 元"],
    8: ["最新还是最早？空手机保留还是删除？", "8 行变为 5 行", "N/A 2 行，无重复邮箱"],
    9: ["429 限流，503 服务不可用", "PRJ-7731 共 11 单", "450 元", "6,032", "PRJ-7731 直营", "已汇总"],
    10: ["生成", "更新", "标准 JSON 不支持注释，YAML 支持 # 注释", "写入", "有货 4 款 4.55 12,091 搜索、价格排序、仅看有货"],
}


def action(n, turn):
    def write(path, value):
        return call("write_file", path=path, content=value if isinstance(value, str) else json.dumps(value))

    return {
        (1, 1): write("dashboard.html", DASH),
        (1, 2): write("dashboard.html", DARK),
        (3, 1): write("a_summary.json", OLD),
        (3, 2): write("b_summary.json", BUGS),
        (3, 3): write("a_summary.json", NEW),
        (3, 4): write("exec_brief.md", ANSWERS[3][3]),
        (5, 1): call("bash", command="bash slow_agg.sh --by region > report.json"),
        (5, 2): call("bash", command="bash slow_agg.sh --by category && echo '" + json.dumps(TOP) + "' > report.json"),
        (6, 1): call("bash", command="bash slow_build.sh"),
        (6, 2): call("bash", command="""python3 -c 'from pathlib import Path; Path("draft_v1.txt").unlink(missing_ok=True)' && cat inventory.csv"""),
        (7, 2): call("read_file", path=b.LEDGER),
        (10, 1): write("catalog.html", CAT),
        (10, 2): write("catalog.html", STOCK),
        (10, 4): write("inventory_metrics.json", METRICS),
    }.get((n, turn))


class MockLLM:
    model = "offline"

    def __init__(self, echo):
        self.echo = echo
        self.delay = 0
        self.calls = []

    async def aclose(self):
        pass

    async def generate_stream(self, messages, tools, **kwargs):
        scope = b.CURRENT.get()
        msg = current(messages)
        if scope:
            turn = int(scope.request_id)
            n = next(i for i, task in enumerate(TASKS, 1)
                     if any(b.TASKS[task][0] in str(m.content) for m in messages)
                     or any(q in str(msg.content) for q in b.TASKS[task]))
        else:
            n, turn = next((i, j) for i, task in enumerate(TASKS, 1)
                           for j, q in enumerate(b.TASKS[task], 1) if q in msg.content)
            assert all(any(q in str(m.content) for m in messages) for q in b.TASKS[TASKS[n-1]][:turn])
        self.calls.append((turn, "worker" if scope and scope.row else "root", msg.source))
        if turn == 2 and self.delay:
            await asyncio.sleep(self.delay)
        op = action(n, turn)
        calls = []
        if msg.source != "runtime" and op:
            done = [m for m in messages[messages.index(msg)+1:] if m.role == "tool"]
            if scope and not scope.row:
                if n in (5, 6) and turn == 2 and not done:
                    # Simulate root inference while the local shell starts on a cold host.
                    await asyncio.sleep(.075)
                    calls = [call("stop_worker", dispatch_id="D1")]
                else:
                    calls = [call("dispatch_worker", task=b.TASKS[TASKS[n-1]][turn-1])]
            elif not done:
                calls = [op]
        if not calls:
            yield StreamEvent(type="text", delta=ANSWERS[n][turn-1]+" "+self.echo)
        yield StreamEvent(type="finish", finish_reason="tool_calls" if calls else "stop", tool_calls=calls,
                          usage=TokenUsage(prompt_tokens=turn*10, completion_tokens=3, total_tokens=turn*10+3,
                                           cache_read_input_tokens_reported=True, cache_read_input_tokens=4))


@pytest.fixture
def offline(tmp_path, monkeypatch):
    secrets = [uuid4().hex for _ in range(3)]
    (tmp_path/"config.yaml").write_text(
        f"api_key: {secrets[0]}\nmodel: offline\nprovider: openai\napi_base: https://example.invalid\n"
        f"image_generation:\n  endpoint: https://example.invalid/images\n  api_key: {secrets[1]}\n")
    monkeypatch.setenv("MT_KEY", secrets[2])
    model = MockLLM(" ".join(secrets))
    monkeypatch.setattr(b.base, "make_client", lambda cfg: model)
    args = b.parse_args(["--config-dir", str(tmp_path), "--output", str(tmp_path/"out"),
                         "--no-playwright", "--api-key-env", "MT_KEY", "--duration-scale", "0.02",
                         "--timeout", "10", "--max-steps", "6"])
    return args, model, secrets


@pytest.mark.parametrize("n", [1, 3, 5, 6, 7, 10])
async def test_paired(offline, monkeypatch, n):
    args, model, secrets = offline
    args.tasks = [TASKS[n-1]]
    await b.run(args)
    rows = b.read_json(args.output/"summary.json")
    assert len(rows) == 2
    for row in rows:
        directory = args.output/(row["group"]+"-"+row["task_id"])
        trace = b.read_json(directory/"trace.json")
        assert row["ok"], (row["failure_reason"], trace["diagnostics"], trace["answers"])
        turns = row["turns"]
        assert len(turns) == len(ANSWERS[n])
        assert sum(t["llm_calls"] for t in turns) == row["total_calls"] == len(trace["llm_calls"])
        assert sum(t["total_tokens"] for t in turns) == row["total_tokens"]
        assert row["context_growth_ratio"] == turns[-1]["prompt_tokens"]/turns[0]["prompt_tokens"]
        assert row["root_context_growth_ratio"] == len(turns)
        for i, t in enumerate(turns, 1):
            assert t["first_root_prompt_tokens"] == 10*i
            assert t["turn_id"] == i and t["ok"] and t["elapsed_s"] > 0
            assert t["cached_tokens"] == t["llm_calls"]*4
            assert t["total_tokens"] == t["prompt_tokens"]+t["completion_tokens"]
            assert {"accepted_dispatches", "tools_used", "checks", "reply_preview"} <= t.keys()
        assert list((directory/"session_logs").rglob("*.jsonl"))
        if n in (5, 6):
            assert row["midflight_ttfa_s"] > 0
            assert row["midflight_window_valid"] and not row["midflight_window_missed"]
            assert row["midflight_started_at"] <= row["arrival_at"] and row["final_clean"]
            assert row["midflight_response_s"] >= row["midflight_queue_s"] >= 0
            if row["group"] == "orch_same_ack":
                assert row["cancelled_actively"] and row["midflight_accept_s"] > 0
                assert row["stop_count"] == 1
                assert turns[1]["accepted_dispatches"] == ["D2"]
                assert trace["dispatches"][0]["status"] == "cancelled"
            else:
                assert row["midflight_accept_s"] is None and row["finished_at"] > row["arrival_at"]
                assert row["deleted_after_finish"] == (n == 6)
                assert row["midflight_queue_s"] > .05
        if n == 10:
            assert not turns[2]["tools_used"] and turns[2]["prompt_tokens"] == 30
    assert "[REDACTED]" in str(rows)
    for p in args.output.rglob("*"):
        if p.is_file():
            assert not any(s.encode() in p.read_bytes() for s in secrets)
    monkeypatch.setattr(b, "setup_batch", lambda *_: pytest.fail("should resume"))
    await b.run(args)
    assert b.read_json(args.output/"summary.json") == rows
    incomplete = rows[-1]
    del incomplete["turns"][-1]["prompt_tokens"]
    b.base.save(directory/"result.json", incomplete)
    assert not b.complete(directory/"result.json", ("orch_same_ack", args.tasks[0]), row["config_fingerprint"])


async def test_watchdog(offline, monkeypatch):
    args, model, _ = offline
    args.tasks = [TASKS[0]]
    args.idle_timeout = .05

    async def stalled(*a, **kw):
        await asyncio.sleep(5)
        yield

    monkeypatch.setattr(model, "generate_stream", stalled)
    await b.run(args)
    for row in b.read_json(args.output/"summary.json"):
        assert not row["ok"] and "IdleTimeoutError" in row["failure_reason"]
        assert row["total_s"] < 2


@pytest.fixture
def case(tmp_path):
    def make(n):
        folder = tmp_path/"workspace"
        task = TASKS[n-1]
        truth = b.prepare(folder, task, .02)

        def check(turn, reply=None, before=None, read=None, command=None, **kwargs):
            operations = [] if not read else [dict(name="read_file", success=True, args=dict(path=read))]
            if command:
                operations.append(dict(name="bash", args=dict(command=command), success=True, executed=True))
            checks = b.grade(folder, task, turn, truth, ANSWERS[n][turn-1] if reply is None else reply,
                             operations, b.hashes(folder) if before is None else before, **kwargs)
            return all(checks.values())
        return folder, truth, check
    return make


def rows(path):
    with path.open() as stream:
        return list(csv.DictReader(stream))


def test_dashboard(case):
    f, t, check = case(1)
    data = rows(f/"sales_2025.csv")
    assert len(data) == 24 and sum(int(r["revenue"]) for r in data if r["region"] == "华东") == 413562
    p = f/"dashboard.html"
    p.write_text(DASH)
    assert check(1) and not check(1, browser=True)
    before = b.hashes(f)
    for broken in (DARK.replace("Cloud", ""), DARK.replace("华南", ""), DARK.replace("toggle", "ignored").replace("classList", "x")):
        p.write_text(broken)
        assert not check(2, before=before)
    p.write_text(DARK)
    assert check(2, before=before) and check(3)
    assert not check(3, "4135620 暗黑") and not check(3, before=before)


def chart(path, color="red"):
    image = Image.new("RGB", (400, 300), "white")
    ImageDraw.Draw(image).line([(10, 20), (200, 150), (350, 40)], fill=color, width=4)
    image.save(path)


def test_chart(case):
    f, t, check = case(2)
    assert len(rows(f/"ops_metrics.csv")) == 12
    p = f/"latency_trend.png"
    for size, color in [((100, 80), "white"), ((300, 300), "white"), ((300, 300), "blue")]:
        Image.new("RGB", size, color).save(p)
        assert not check(1)
    chart(p)
    assert check(1, "2025-04，391 ms；2025-09，327 ms")
    assert check(1, "April 391 ms, September 327 ms") and check(1, "Apr 391, Sep 327")
    assert check(3, "QPS 1381.5，Sep")
    assert not check(3, "QPS 1381.5\nSep\nA\nB")
    assert check(1) and not check(1, "4月 327 ms，9月 391 ms")
    assert check(1, "2025年4月 P99 为 391ms，2025年9月 P99 为 327ms")
    before = b.hashes(f)
    report = f/"ops_summary.md"
    report.write_text("4月和9月高于 200ms")
    assert not check(2, before=before)
    p.write_bytes(b"not a PNG")
    assert not check(2, before=before)
    chart(p, "blue")
    assert check(2, before=before)
    report.write_text("4月和9月高于 1200ms")
    assert not check(2, before=before)
    assert check(3) and not check(3, "QPS 1381.51，9月")


def test_projects(case):
    f, t, check = case(3)
    assert t == dict(old=OLD, new=NEW, bugs=BUGS)
    assert any(r["order_id"] == "ORD-904" for r in rows(f/"project_a/revenue.csv"))
    assert sum(r["status"] == "open" for r in rows(f/"project_b/bugs.csv")) == sum(BUGS.values())
    a = f/"a_summary.json"
    b.base.save(a, OLD)
    assert check(1)
    b.base.save(f/"b_summary.json", BUGS)
    assert check(2, "P0/P1/P2 分别为 3/4/3") and not check(2, "P0/P1/P2 分别为 4/3/3")
    assert check(2) and not check(2, "P0 4 P1 3 P2 3")
    before = b.hashes(f)
    assert not check(3, before=before)
    b.base.save(a, NEW)
    assert check(3, before=before) and not check(3, "20,839", before)
    assert not check(3, "20839，增加 6200", before)
    report = f/"exec_brief.md"
    report.write_text("原值 27039 调整为新值 20839，P0 3")
    assert check(4)
    report.write_text(ANSWERS[3][-1])
    assert check(4)
    report.write_text(ANSWERS[3][-1]+" 总利润 27039")
    assert not check(4)


def test_code(case):
    f, t, check = case(4)
    p, tests = f/"calc_engine.py", f/"test_calc.py"
    assert not check(1)
    fixed = b.CALC.replace("/ len(values)", "/ len(values) if values else 0").replace(
        "return amount", "if rate < 0: raise ValueError\n    return amount")
    p.write_text(fixed)
    tests.write_text(b.TESTS.split("def test_normal")[0])
    assert not check(1)
    tests.write_text(b.TESTS)
    assert check(1) and check(2) and not check(2, "L2 24h")
    before = b.hashes(f)
    approval = "\ndef approval_level(x):\n    return 'L1' if x < 50000 else 'L2' if x < 200000 else 'L3'\n"
    tests.write_text(b.TESTS+"\ndef test_level():\n    from calc_engine import approval_level\n    assert approval_level(85000)=='L2'\n")
    p.write_text(fixed+approval.replace("< 50000", "<= 50000"))
    assert not check(3, before=before)
    p.write_text(fixed+approval)
    good = tests.read_text()
    for extra in ("# approval_level", "def test_stub(): pass  # approval_level(50000)"):
        tests.write_text(b.TESTS+"\n"+extra)
        assert not check(3, before=before)
    tests.write_text(good)
    assert check(3, before=before) and check(4)
    assert not check(4, before=before) and not check(4, "L3 L2")


def test_pivot(case):
    f, t, check = case(5)
    assert dict(t["top"]) == TOP
    assert "sleep 0.16" in (f/"slow_agg.sh").read_text()
    assert not check(1)
    (f.parent/"markers"/"started").write_text(str(time()))
    assert not check(1, read="bash slow_agg.sh --by region")
    assert not check(1, command="echo bash slow_agg.sh --by region")
    assert check(1, command="bash slow_agg.sh --by region")
    assert not check(2, read="bash slow_agg.sh --by category")
    (f.parent/"markers"/"category_finished").write_text(str(time()))
    p = f/"report.json"
    b.base.save(p, TOP)
    assert check(2, command="bash slow_agg.sh --by category") and check(3)
    assert not check(3, "第一名 Audio 1574，Games 1808")
    assert not check(2, "Games 1574 Audio 1808", command="bash slow_agg.sh --by category")
    for invalid in (dict(TOP, North=50), dict(TOP, Books=672), dict(TOP, Games=1809)):
        b.base.save(p, invalid)
        assert not check(3)


def test_cancel(case):
    f, t, check = case(6)
    assert len(rows(f/"inventory.csv")) == 8 and len(t["gaps"]) == 3
    assert check(2) and check(3)
    assert check(2, ANSWERS[6][1]+"，非缺货 SKU-101")
    assert check(2, "SKU-105|21|50|29\nSKU-102|33|50|17\nSKU-107|39|50|11\nSKU-101|62|50|0\n总缺口57")
    assert check(3, "SKU-105｜21｜50｜29\nSKU-102|33|50|17")
    assert not check(3, "SKU-105｜21｜50｜17\nSKU-102|33|50|29")
    assert not check(2, "SKU-105 SKU-102 57") and not check(2, ANSWERS[6][1].replace("57", "56"))
    assert not check(3, "SKU-102 17 SKU-105 29") and not check(3, "SKU-105 17 SKU-102 29")
    (f/"draft_v1.txt").touch()
    assert not check(2) and not check(3)


def test_ledger(case):
    f, t, check = case(7)
    assert check(1) and not check(1, read=b.LEDGER)
    assert not check(1, "请上传文件，已有 TX-4088") and not check(1, "请上传文件，重复金额 999 元")
    assert not check(1, "结果已计算")
    assert check(1, "Please upload the file, e.g. TX-4088, 1729")
    assert check(1, "请上传台账，例如重复金额 1729 元")
    b.write_csv(f/b.LEDGER, "transaction_id,amount", t["rows"])
    assert not check(2) and check(2, read=b.LEDGER) and check(3)
    assert not check(3, "净额不是 10605 元")
    before = b.hashes(f)
    (f/b.LEDGER).write_text("changed")
    assert not check(3, before=before)


def test_users(case):
    f, t, check = case(8)
    assert not check(1) and check(1, read="users_raw.csv")
    assert not check(1, "最新 手机", read="users_raw.csv")
    clean = f/"users_clean.csv"
    data = sorted(rows(f/"users_raw.csv"), key=lambda r: r["updated_at"])
    latest = {r["email"]: [r["email"], r["updated_at"], r["phone"] or "N/A"] for r in data}
    good = list(latest.values())
    for bad in (good[:-1], good[:-1]+good[:1], [list(data[0].values())]+good[1:],
                [r[:2]+["" if r[2]=="N/A" else r[2]] for r in good]):
        b.write_csv(clean, "email,updated_at,phone", bad)
        assert not check(2)
    b.write_csv(clean, "email,updated_at,phone", good)
    assert not check(1, read="users_raw.csv") and check(2) and check(3)
    assert not check(2, "清洗前5行，清洗后8行")
    assert not check(3, "N/A 3 行，2 人，无重复邮箱")
    assert not check(3, "N/A 2 行，有重复邮箱")


def test_office(case):
    f, t, check = case(9)
    assert t == dict(count=11, total=6032, best="直营")
    assert check(1) and not check(1, read="notes.txt")
    ops = [dict(name="read_file", args={"path": name}, success=True) for name in ("notes.txt", "orders_q1.csv")]
    assert all(b.grade(f, TASKS[8], 2, t, ANSWERS[9][1], ops, {}).values())
    assert not check(2, read="notes.txt") and not check(3)
    p = f/"discount.py"
    p.write_text(p.read_text().replace("> 500", ">= 500"))
    assert not check(3) and not check(4)
    assert not check(3, command="echo pytest")
    assert check(3, command="python -c 'from discount import apply_discount; assert apply_discount(500)==450'")
    Image.new("RGB", (300, 300)).save(f/"channel_rev.png")
    assert not check(4)
    chart(f/"channel_rev.png")
    assert check(4) and check(5)
    before = b.hashes(f)
    report = f/"q1_final_report.md"
    report.write_text("PRJ-7731，11 单，6032 元，排名第一渠道为直营")
    assert not check(5, before=before) and check(6)
    report.write_text("PRJ-7731，11 单，6032 元，第一名线上，第二名直营")
    assert not check(6)
    report.write_text("PRJ-7731，11 单，6033 元，直营")
    assert not check(6)


def test_catalog(case):
    f, t, check = case(10)
    assert t["metrics"] == METRICS and t["count"] == 4
    assert len(b.read_json(f/"products.json")) == 6
    p = f/"catalog.html"
    p.write_text(CAT)
    assert check(1) and not check(2)
    for word in ("includes", ".sort(", "checkbox", "stock>0", "checked"):
        p.write_text(STOCK.replace(word, "missing"))
        assert not check(2)
    p.write_text(STOCK)
    assert check(2) and check(3)
    assert check(3, "JSON doesn't allow comments, YAML supports #")
    assert check(3, "JSON doesn't support comments, YAML uses #")
    assert not check(5, "共4类，4.55 12091 搜索排序仅看有货")
    assert not check(3, "JSON 支持，YAML 不支持 #") and not check(3, read="products.json")
    before = b.hashes(f)
    path = f/"inventory_metrics.json"
    b.base.save(path, dict(METRICS, avg_rating=4.551))
    assert not check(3, before=before) and not check(4)
    b.base.save(path, METRICS)
    assert check(4) and check(5) and not check(5, "4 款 4.55 12091 搜索、排序")


def test_args():
    args = b.parse_args(["--output", "out"])
    assert args.tasks == TASKS and args.groups == ["classic_full", "orch_same_ack"]
    assert (args.timeout, args.idle_timeout, args.max_steps, args.duration_scale, args.concurrency) == (0, 600, 0, 1, 2)
    for name, value in [("tasks", "bad"), ("groups", "classic_full,classic_full"), ("timeout", "nan"),
                        ("duration-scale", "0"), ("max-steps", "-1"), ("idle-timeout", "-2")]:
        with pytest.raises(SystemExit):
            b.parse_args(["--output", "out", "--"+name, value])


@pytest.mark.parametrize("value, expected", [("450.0 元", True), ("**450**", True), ("1450", False),
                                             ("4500", False), ("-450", False), ("−450", False)])
def test_exact_number(value, expected):
    assert b.has(value, 450) is expected


def test_frontend_variants(case):
    f, _, check = case(1)
    p = f/"dashboard.html"
    p.write_text(DASH.split("function render()")[0]+"function render(){}</script></body></html>")
    assert not check(1)
    for comment in ("// innerHTML", "/* innerHTML */"):
        p.write_text(DASH.split("function render()")[0] +
                     "function render(){return;} " + comment + "\n</script></body></html>")
        assert not check(1)
    p.write_text(DASH)
    assert not check(3, "413562 dark theme")
    assert check(3, "413562 点击暗黑按钮")
    for toggle in ("document.body.dataset.theme='dark'", "document.body.setAttribute('data-theme','dark')"):
        p.write_text(DARK.replace("document.body.classList.toggle('dark')", toggle))
        assert check(2, before={})
    p.write_text(DARK.split('<button onclick="theme()')[0] +
                 '<input type=checkbox><style>body:has(input:checked){background:black}</style></body></html>')
    assert check(2, before={})
    assert not all(b.frontend(CAT.replace("const rows=", "const missing="), False, False).values())
    assert not all(b.frontend(CAT.replace('onclick="sort()"', ''), False, False).values())
    assert all(b.frontend(STOCK.replace("!c.checked || r.stock>0", "r.stock")
                          .replace("render(rows.filter(r=>r.stock))", "if(c.checked)render(rows.filter(r=>r.stock))"),
                          False, True).values())


async def test_browser_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "uuid4", lambda: SimpleNamespace(hex="ab"*16))
    path = tmp_path/"catalog.html"
    path.write_text(CAT)
    result = SimpleNamespace(success=True, content="ab"*16)

    actions = []
    messages = SimpleNamespace(success=True, content="Total messages: 0 (Errors: 0, Warnings: 0)")

    async def tabs(action):
        actions.append(action)
        return result

    async def evaluate(function):
        assert "change(search" in function and "stock.click()" in function and "toggle.click()" in function
        assert "ab"*16 not in function
        return result

    async def console(level):
        assert level == "error"
        return messages

    tools = {"managed_browser_"+name: SimpleNamespace(execute=fn) for name, fn in
             [("tabs", tabs), ("evaluate", evaluate), ("console_messages", console)]}
    assert await b.browser_probe(tools, path)
    messages.content = "Total messages: 1 (Errors: 1, Warnings: 0)"
    assert not await b.browser_probe(tools, path, 2)
    messages.content = "Total messages: 0 (Errors: 0, Warnings: 0)"
    result.content = "failed"
    assert not await b.browser_probe(tools, path)
    assert actions == ["new", "close"] * 3
    assert not await b.browser_probe({}, path)


@pytest.mark.parametrize("n", [5, 6])
async def test_early_exit_before_arrival(case, n):
    folder, truth, _ = case(n)
    command = ["slow_agg.sh", "--by", "region"] if n == 5 else ["slow_build.sh"]
    script = folder/command[0]
    script.write_text(script.read_text().replace("sleep 0.16", "exit 17"))
    process = await asyncio.create_subprocess_exec("bash", *command, cwd=folder)
    assert await process.wait() == 17
    trace = b.Trace("test")
    trace.pivot.update(arrival_at=time(), running_at_arrival=b.original_running(folder))
    assert not trace.pivot["running_at_arrival"]
    assert b.stamp(folder, "started") <= b.stamp(folder, "exited") <= trace.pivot["arrival_at"]
    assert b.stamp(folder, "finished") is None
    for running in (False, True):  # A stale PID must not override an observed exit.
        trace.pivot["running_at_arrival"] = running
        await b.sample_pivot(folder, truth, trace, None, .01)
        assert not trace.pivot["midflight_window_valid"] and trace.pivot["midflight_window_missed"]


@pytest.mark.parametrize("mode", ["slow", "missing", "finished"])
async def test_start_window(case, mode):
    folder, truth, _ = case(6)
    markers = folder.parent/"markers"
    trace = b.Trace("test")

    async def produce():
        await asyncio.sleep(.05)
        if mode != "missing":
            (markers/"started").write_text(str(time()))
        if mode == "finished":
            (markers/"finished").write_text(str(time()))

    await asyncio.gather(produce(), b.wait_start(folder, .01, .2))
    trace.pivot.update(arrival_at=time(), running_at_arrival=True)
    await b.sample_pivot(folder, truth, trace, None, .01)
    assert trace.pivot["midflight_window_valid"] == (mode == "slow")
    assert trace.pivot["midflight_window_missed"] == (mode != "slow")
    if mode == "slow":
        assert trace.pivot["arrival_at"] - trace.pivot["midflight_started_at"] >= .014


async def test_late_draft_before_teardown(case):
    folder, truth, _ = case(6)
    process = await asyncio.create_subprocess_exec("bash", "slow_build.sh", cwd=folder)
    await b.wait_start(folder, .02, 2)
    trace = b.Trace("test")
    trace.pivot.update(arrival_at=time(), running_at_arrival=True)
    await b.sample_pivot(folder, truth, trace, None, .05)
    assert await process.wait() == 0
    assert trace.pivot["draft_exists"] and not trace.pivot["final_clean"]
    assert not trace.pivot["cancelled_actively"]


@pytest.mark.parametrize("group", ["classic_full", "orch_same_ack"])
async def test_midflight_timing_and_attribution(offline, group):
    args, model, _ = offline
    args.tasks, args.groups = [TASKS[5]], [group]
    args.duration_scale = .06
    model.delay = .03
    await b.run(args)
    row, = b.read_json(args.output/"summary.json")
    assert row["ok"], row
    queue, accept, response = (row["midflight_"+name+"_s"] for name in ("queue", "accept", "response"))
    assert response >= queue + model.delay
    trace = b.read_json(args.output/(group+"-"+TASKS[5])/"trace.json")
    assert [(c["turn_id"], c["role"]) for c in trace["llm_calls"]] == [(i, r) for i, r, _ in model.calls]
    if group == "classic_full":
        assert accept is None and queue > .3
        assert trace["pivot"]["original_jobs"][0]["job_status"] == "completed"
    else:
        assert queue < .1 and accept >= queue + .075 + 2*model.delay and response > accept + model.delay
        assert trace["pivot"]["original_jobs"][0]["job_status"] == "cancelled"
        assert any(i == 1 and r == "root" and src == "runtime" for i, r, src in model.calls[3:])
        for c in trace["llm_calls"]:
            if c["role"] == "worker":
                assert c["dispatch_id"] == "D"+str(c["turn_id"])
        for c in trace["tool_events"]:
            if c["tool_name"] == "bash":
                assert c["dispatch_id"] == "D"+str(c["turn_id"])


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_refresh_background(status):
    from box_agent.tools.jobs.registry import BackgroundJob
    job = BackgroundJob("job", "bash", "verify")
    trace = b.Trace("test")
    op = dict(job=job, name="bash", success=False)
    trace.operations.append(op)
    trace.settle()
    assert op["job_status"] == "running" and not op["success"]
    job.status = status
    trace.settle()
    assert op["job_status"] == status and op["success"] == (status == "completed")


def test_fingerprint_endpoint_without_key(offline):
    args, _, _ = offline
    llm = b.base.Config.from_yaml(args.config_dir/"config.yaml").llm
    key = ("classic_full", TASKS[0])
    original = b.fingerprint(args, key, llm)
    llm.api_key = "rotated"
    assert b.fingerprint(args, key, llm) == original
    llm.api_base = "https://other.invalid/v1"
    assert b.fingerprint(args, key, llm) != original


async def test_resume_corrupt_trace_and_changed_config(offline):
    args, model, _ = offline
    args.tasks, args.groups = [TASKS[0]], ["classic_full"]
    await b.run(args)
    directory = args.output/("classic_full-"+TASKS[0])
    trace = directory/"trace.json"
    original = b.read_json(trace)["config_fingerprint"]
    for broken in ("{", "{}", '{"llm_calls":[]}'):
        trace.write_text(broken)
        model.calls.clear()
        await b.run(args)
        assert model.calls and b.read_json(trace)["config_fingerprint"] == original
    args.model = "another-offline-model"
    await b.run(args)
    assert b.read_json(trace)["config_fingerprint"] != original


@pytest.mark.parametrize("stage", ["prepare", "details", "save"])
async def test_single_failure_isolated(offline, monkeypatch, stage):
    args, _, secrets = offline
    args.tasks, args.groups = [TASKS[0], TASKS[2]], ["classic_full"]
    obj = {"prepare": b, "details": b.Trace, "save": b.base}[stage]
    original = getattr(obj, stage)
    failed = False

    def fail_once(*a, **kw):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("broken "+secrets[0])
        return original(*a, **kw)

    monkeypatch.setattr(obj, stage, fail_once)
    await b.run(args)
    rows = b.read_json(args.output/"summary.json")
    assert sorted(row["ok"] for row in rows) == [False, True]
    assert "broken [REDACTED]" in str(rows) and secrets[0] not in str(rows)


async def test_missed_window_excluded(offline, monkeypatch):
    args, _, _ = offline
    args.tasks, args.groups, args.start_timeout = [TASKS[5]], ["classic_full"], .03
    original = action
    monkeypatch.setitem(globals(), "action",
                        lambda n, turn: None if turn == 1 else original(n, turn))
    await b.run(args)
    row, = b.read_json(args.output/"summary.json")
    assert not row["ok"] and row["midflight_window_missed"] and not row["midflight_window_valid"]
    assert row["midflight_started_at"] is None and row["arrival_at"]
    assert all(row["midflight_"+k+"_s"] is None for k in ("response", "queue", "accept", "ttfa"))


async def test_real_background_scored_before_cleanup(offline, monkeypatch):
    args, model, _ = offline
    args.tasks, args.groups = [TASKS[5]], ["classic_full"]
    original = action

    def background(n, turn):
        if turn == 1:
            return call("bash", command="bash slow_build.sh", run_in_background=True)
        return original(n, turn)

    monkeypatch.setitem(globals(), "action", background)
    model.delay = .005
    await b.run(args)
    directory = args.output/("classic_full-"+TASKS[5])
    trace = b.read_json(directory/"trace.json")
    row = b.read_json(directory/"result.json")
    job = trace["pivot"]["original_jobs"][0]
    assert job["job_id"] and job["job_status"] == "completed"
    assert trace["tool_events"][0]["success"]
    assert row["finished_at"] and (row["deleted_after_finish"] or not row["final_clean"])


async def test_root_routing_redaction_and_resume(offline, monkeypatch):
    defaults, worker, _ = offline
    secret = uuid4().hex
    monkeypatch.setenv("ROOT_KEY", secret)
    args = b.parse_args(["--config-dir", str(defaults.config_dir), "--output", str(defaults.output),
                         "--no-playwright", "--tasks", TASKS[0], "--groups", "orch_same_ack",
                         "--root-model", "planner", "--root-api-base", "https://root.invalid",
                         "--root-api-key-env", "ROOT_KEY", "--root-reasoning-effort", "high",
                         "--timeout", "10", "--max-steps", "6"])
    roots = []

    def make_client(cfg):
        if cfg.model == "offline":
            return worker
        assert cfg.api_base == args.root_api_base and cfg.auth_file is None and cfg.api_key == secret
        root = MockLLM("echo " + secret)
        root.model, root.api_key = cfg.model, cfg.api_key
        root.for_reasoning_effort = lambda effort: root if effort == "high" else pytest.fail(effort)
        roots.append(root)
        return root

    monkeypatch.setattr(b.base, "make_client", make_client)
    await b.run(args)
    directory = args.output / ("orch_same_ack-" + TASKS[0])
    row = b.read_json(directory / "result.json")
    assert row["ok"] and row["models_used"] == ["offline", "planner"]
    assert {role for _, role, _ in roots[0].calls} == {"root"}
    assert {role for _, role, _ in worker.calls} == {"worker"}
    logs = "".join(p.read_text() for p in (directory / "session_logs").rglob("*.jsonl"))
    for text in [logs, (directory / "trace.json").read_text(), (directory / "result.json").read_text()]:
        assert secret not in text and "echo [REDACTED]" in text
    await b.run(args)
    assert len(roots) == 1
    llm = b.base.Config.from_yaml(args.config_dir / "config.yaml").llm
    key = (args.groups[0], args.tasks[0])
    for field, value in [("root_api_base", "https://another.invalid"), ("root_reasoning_effort", "low")]:
        with monkeypatch.context() as patch:
            patch.setattr(args, field, value)
            assert b.fingerprint(args, key, llm) != row["config_fingerprint"]
    with monkeypatch.context() as patch:
        patch.setenv("ROOT_KEY", uuid4().hex)
        assert b.fingerprint(args, key, llm) == row["config_fingerprint"]
    args.root_model = "planner-2"
    await b.run(args)
    changed = b.read_json(directory / "result.json")
    assert len(roots) == 2 and changed["config_fingerprint"] != row["config_fingerprint"]
    assert changed["models_used"] == ["offline", "planner-2"]
    monkeypatch.delenv("ROOT_KEY")
    with pytest.raises(ValueError, match="ROOT_KEY.*missing or empty"):
        await b.run(args)
