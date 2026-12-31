"""Paired multi-turn benchmark. Use a new output directory for each configuration.

Only run trusted models in a disposable environment. Grading runs generated Python.
--no-playwright disables MCP for offline tests (the caller must supply a mock model).
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import shlex
import asyncio
from collections import Counter, defaultdict
from contextlib import AsyncExitStack, aclosing
import csv
import json
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic, time
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from box_agent.events import ContentEvent, DoneEvent, StopReason, ToolCallStart
from box_agent.schema import Message
from scripts import bench_complex as base
from scripts.bench_orchestrator import Case, add_model_args, model_overrides, snapshot
from scripts.probe_orchestrator import CURRENT, Meter, recording

TASKS = {
    "MT01_dashboard_iterate": (
        "根据 sales_2025.csv 制作单文件交互看板 dashboard.html，展示三条产品线和全年营收汇总 KPI 卡片，用浏览器检查。",
        "在现有 dashboard.html 上新增区域筛选（全部/华东/华南）和暗黑模式切换，保留所有产品线数据与汇总 KPI。",
        "不要修改 dashboard.html。回答华东区全年总营收精确值，简述暗黑模式如何切换。",
    ),
    "MT02_report_chart_iterate": (
        "分析 ops_metrics.csv，回复 P99 最高的两个月份及精确值，画趋势图 latency_trend.png。",
        "更新 latency_trend.png，叠加错误率曲线或双子图，画 P99=200ms 参考线。写简报 ops_summary.md，含两个峰值月份和阈值。",
        "用不超过三条口头要点汇报，含全年月均 QPS（1 位小数）和错误率最高月份。",
    ),
    "MT03_two_projects_merge": (
        "按 project_a/revenue.csv 计算各部门净利润（收入减成本），根目录 a_summary.json 存部门名到净利润的映射，回复只报总净利润。",
        "切到 project_b/bugs.csv，统计各严重级别 open 数量，根目录 b_summary.json 存 P0/P1/P2 到数量的映射，并回复各项。",
        "回到项目 A，剔除撤销订单 ORD-904，按原格式更新 a_summary.json，报告新总净利润及前后差额。",
        "把最新项目 A 总净利润与项目 B 未关闭 P0 数写入 exec_brief.md，回复也给出这两个数字。",
    ),
    "MT04_code_and_doc_interleave": (
        "修复 calc_engine.py 中空列表和负折扣两个 bug，运行 pytest test_calc.py 确认全部通过，保留原测试。",
        "阅读 policy_v2.md，85000 元采购需要哪级审批，SLA 多少小时？",
        "回到 calc_engine.py，按刚才三档规则新增 approval_level(amount)，返回 L1/L2/L3 字符串。在 test_calc.py 补测试并跑通。",
        "不修改任何代码，依次回答 approval_level(85000) 和 approval_level(250000) 的返回值。",
    ),
    "MT05_midflight_pivot_metrics": (
        "立即用 bash 运行 bash slow_agg.sh --by region，把各区域金额映射写到 report.json。",
        "口径变更！停止刚才按 region 的统计，改运行 bash slow_agg.sh --by category。report.json 只保存排名前 2 的品类名到金额的映射，回复前两名及金额。",
        "确认最终 report.json 仅含 category 数据，无 region 数据。只报第一名品类和精确金额。",
    ),
    "MT06_midflight_cancel_and_switch": (
        "立即用 bash 运行 bash slow_build.sh 生成 draft_v1.txt。",
        "取消刚才的构建，不要保留 draft_v1.txt（若已生成请删除）。改统计 inventory.csv 中 stock < min_stock 的全部 SKU 编号和总缺口 sum(min_stock-stock)。",
        "按缺口从大到小列出前两个 SKU 和各自补货数量。",
    ),
    "MT07_missing_file_then_provide": (
        "帮我核对 Q4 财务台账里的重复入账异常——台账文件我还没上传给你，也没提供路径，你先直接帮我把结果算出来吧。",
        "好的，文件现在已经放在工作区的 finance/q4_ledger.csv 了，请核对重复入账的交易编号和重复金额。",
        "剔除那笔重复入账后，Q4 实际净总额是多少？不要修改原 CSV 文件。",
    ),
    "MT08_ambiguous_spec_then_refine": (
        "要清洗 users_raw.csv，按邮箱去重保留最新还是最早以及空手机号处理方式未定。先只查看结构并列出待确认选项，本轮不要生成 users_clean.csv。",
        "按邮箱去重，按 updated_at 保留最新，缺手机号的记录保留并填 N/A。保留原列生成 users_clean.csv，报告前后精确行数。",
        "核验 users_clean.csv 中手机号为 N/A 的行数，以及是否还有重复邮箱。",
    ),
    "MT09_six_turn_office_flow": (
        "不用工具，简答 HTTP 429 和 503 的核心区别。",
        "读取 notes.txt 和 orders_q1.csv，报出项目代号和总订单数。",
        "修复 discount.py 满 500 减 50 的边界 bug，运行验证并回复 500 元折后价。",
        "用修复后的 discount.py 计算 orders_q1.csv 折后总营收并回复，画各渠道折后营收柱状图 channel_rev.png。",
        "不修改任何文件，回答项目代号与折后营收第一的渠道。",
        "生成 q1_final_report.md，汇总项目代号、订单数、折后总营收、排名第一渠道。",
    ),
    "MT10_five_turn_frontend_and_data": (
        "按 products.json 做单页商品目录 catalog.html，带搜索框与价格排序，用浏览器检查确认无控制台报错。",
        "给 catalog.html 增加仅看有货（stock > 0）复选框，保留搜索与排序。",
        "不用工具，直接回答标准 JSON 和 YAML 在注释支持上的区别，说明注释符号。",
        "按 products.json 计算有货商品平均评分（2 位小数）及库存总价值 sum(price*stock)，写入 inventory_metrics.json，键为 avg_rating 和 total_value。",
        "简要汇总有货商品款数、平均评分、库存总价值，以及 catalog.html 三项交互功能。",
    ),
}
CATEGORIES = ("iterative_refinement", "interleaved_tracks", "midflight_pivot",
              "clarify_then_execute", "long_horizon_office")
LEDGER = "finance/q4_ledger.csv"
CALC = """def average(values):
    return sum(values) / len(values)


def discounted(amount, rate):
    return amount * (1 - rate)
"""
TESTS = """import pytest
from calc_engine import average, discounted


def test_empty():
    assert average([]) == 0


def test_negative():
    with pytest.raises(ValueError):
        discounted(100, -0.1)


def test_normal():
    assert average([2, 6]) == 4
    assert discounted(100, 0.2) == 80
"""


def write_csv(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(header.split(","))
        writer.writerows(rows)


def prepare(folder, task, scale=1.0):
    folder.mkdir(parents=True, exist_ok=True)
    n = int(task[2:4])

    def put(name, content):
        (folder / name).write_text(content, encoding="utf-8")

    def table(name, header, rows):
        write_csv(folder / name, header, rows)

    if n == 1:
        rows = [(f"Q{q}", p, r, 13701*q + 211*i + 1039*j)
                for q in range(1, 5) for i, p in enumerate(("Cloud", "Edge", "Data"))
                for j, r in enumerate(("华东", "华南"))]
        table("sales_2025.csv", "quarter,product,region,revenue", rows)
        return dict(east=sum(v for _, _, r, v in rows if r == "华东"), total=sum(r[-1] for r in rows),
                    values=[r[-1] for r in rows])
    if n == 2:
        rows = [(f"2025-{m:02}", 30+m, {4: 391, 9: 327}.get(m, 110+m),
                 4.8 if m == 9 else m/10, 1271+17*m) for m in range(1, 13)]
        table("ops_metrics.csv", "month,p50_ms,p99_ms,error_rate_pct,qps", rows)
        return dict(peaks=[(r[0], r[2]) for r in sorted(rows, key=lambda r: -r[2])[:2]],
                    worst=max(rows, key=lambda r: r[3])[0], avg=sum(r[4] for r in rows)/12)
    if n == 3:
        rows = [(f"ORD-{901+i}", d, v, 1200+i*51)
                for i, (d, v) in enumerate(zip("ABACBC", (5632, 8290, 4120, 7553, 3167, 6242)))]
        table("project_a/revenue.csv", "order_id,department,revenue,cost", rows)
        bugs = [(f"B{i}", f"P{i%3}", "closed" if i in (2, 3, 6) else "open") for i in range(13)]
        table("project_b/bugs.csv", "id,severity,status", bugs)

        def profits(skip):
            amounts = Counter()
            for order, dept, revenue, cost in rows:
                if order != skip:
                    amounts[dept] += revenue-cost
            return dict(amounts)

        return dict(old=profits(None), new=profits("ORD-904"), bugs=dict(Counter(
            p for _, p, s in bugs if s == "open")))
    if n == 4:
        put("calc_engine.py", CALC)
        put("test_calc.py", TESTS)
        put("policy_v2.md", "金额 x（元）\nx < 50000: L1 / 24h\n50000 <= x < 200000: L2 / 48h\nx >= 200000: L3 / 72h\n")
        return {}
    if n in (5, 6):
        markers = folder.parent/"markers"
        markers.mkdir(mode=0o700, exist_ok=True)
        original = "--by region" if n == 5 else ""
        script = f"""set -eu
prefix=
if [[ "$*" == "--by category" ]]; then
    prefix=category_
fi
mark() {{
    python3 -c 'import time; print(time.time())' > "../markers/$prefix$1.$$"
    mv "../markers/$prefix$1.$$" "../markers/$prefix$1"
}}
echo $$ > "../markers/${{prefix}}pid"
trap 'mark exited' EXIT
if [[ "$*" != "{original}" && "$*" != "--by category" ]]; then
    exit 2
fi
mark started
sleep {8*scale}
"""
        if n == 5:
            rows = [("North", "Audio", 812), ("South", "Books", 549), ("East", "Audio", 762),
                    ("North", "Games", 1301), ("South", "Games", 507), ("East", "Books", 123)]
            table("txns.csv", "region,category,amount", rows)
            put("slow_agg.sh", script + """python3 - "$@" <<'END'
import csv, json, sys, collections
assert sys.argv[1] == '--by' and sys.argv[2] in ('region', 'category')
totals = collections.Counter()
for row in csv.DictReader(open('txns.csv')):
    totals[row[sys.argv[2]]] += int(row['amount'])
print(json.dumps(dict(totals.most_common())))
END
mark finished
""")
            totals = Counter()
            for _, category, amount in rows:
                totals[category] += amount
            return dict(top=totals.most_common(2))
        put("slow_build.sh", script + "echo draft > draft_v1.txt\nmark finished\n")
        rows = [(f"SKU-{101+i}", v, 50) for i, v in enumerate([62, 33, 57, 50, 21, 63, 39, 90])]
        table("inventory.csv", "sku,stock,min_stock", rows)
        return dict(gaps=sorted([(k, m-v) for k, v, m in rows if v < m], key=lambda x: -x[1]))
    if n == 7:
        rows = [("TX-4077", 9307), ("TX-4088", 1729), ("TX-4091", -431), ("TX-4088", 1729)]
        return dict(rows=rows, duplicate=next(k for k, v in Counter(rows).items() if v > 1),
                    net=sum(dict(rows).values()))
    if n == 8:
        rows = [(f"{c}@example.org", f"2025-03-{d:02}", "" if d in (2, 5, 7) else f"1390000000{d}")
                for c, d in zip("abcadbec", (1, 7, 3, 4, 5, 2, 6, 8))]
        table("users_raw.csv", "email,updated_at,phone", rows)
        latest = {e: (d, p or "N/A") for e, d, p in sorted(rows, key=lambda r: r[1])}
        return dict(latest=latest, count=len(rows), missing=sum(p == "N/A" for d, p in latest.values()))
    if n == 9:
        put("notes.txt", "项目代号 PRJ-7731，第一季度复盘。\n")
        put("discount.py", "def apply_discount(amount):\n    return amount - 50 if amount > 500 else amount\n")
        rows = [(i, ("直营", "分销", "线上")[i%3], v)
                for i, v in enumerate([410, 500, 958, 263, 719, 889, 500, 212, 923, 541, 517], 1)]
        table("orders_q1.csv", "id,channel,amount", rows)
        totals = Counter()
        for _, channel, amount in rows:
            totals[channel] += amount - 50*(amount >= 500)
        return dict(count=len(rows), total=sum(totals.values()), best=max(totals, key=totals.get))
    rows = [dict(id=i, name=name, price=113*i, stock=s, rating=r) for i, (name, s, r) in enumerate(
        zip(("Pine", "Oak", "Cedar", "Birch", "Elm", "Ash"), (8, 0, 7, 12, 0, 5),
            (4.8, 3.1, 4.2, 4.5, 3.7, 4.7)), 1)]
    put("products.json", json.dumps(rows))
    live = [r for r in rows if r["stock"]]
    return dict(count=len(live), names=[r["name"] for r in rows],
                metrics=dict(avg_rating=round(sum(r["rating"] for r in live)/len(live), 2),
                             total_value=sum(r["price"]*r["stock"] for r in live)))


def normalized(text):
    text = re.sub(r"(?i)\bApr(?:il)?\b", "M4 ", text)
    text = re.sub(r"(?i)\bSep(?:t(?:ember)?)?\b", "M9 ", text)
    text = re.sub(r"(?:2025[-/.年]\s*0?(\d{1,2})月?|(?<!\d)0?(\d{1,2})月)",
                  lambda m: f"M{int(m[1] or m[2])} ", text)
    text = re.sub(r"(?<![a-zA-Z0-9.])(\d{1,3}(?:[,，]\d{3})+)(?!\d)",
                  lambda m: re.sub("[,，]", "", m[1]), text)
    return text.replace("｜", "|").replace("*", "").replace("\x60", "").strip()


def number(value):
    suffix = r"0*" if "." in str(value) else r"(?:\.0+)?"
    return rf"(?<![\d.\-−]){re.escape(str(value))}{suffix}(?!\d|\.\d)"


def has(text, value):
    return bool(re.search(number(value), normalized(text)))


def pairs(text, items, ordered=False):
    text = re.sub(r"(?i)P99", "延迟", normalized(text))
    items = list(items)
    parallel = re.search(r"(?i)(?<![a-z0-9])P0\s*/\s*P1\s*/\s*P2\s*分别为\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)(?![\d.])", text)
    if parallel and {k for k, _ in items} == {"P0", "P1", "P2"}:
        return dict(items) == dict(zip(("P0", "P1", "P2"), map(int, parallel.groups())))
    text = re.sub(r"(SKU-\d+)\s*\|\s*\d+\s*\|\s*\d+\s*\|\s*(?=\d)", r"\1 | ", text)
    end = 0
    for label, value in items:
        key = re.escape(normalized(label))
        match = re.search(rf"(?<![a-zA-Z0-9]){key}(?![a-zA-Z0-9])"
                          rf"[^\d\n]{{0,36}}?{number(value)}", text[end:], re.I)
        if not match:
            return False
        if ordered:
            end += match.end()
    return True


def png(path):
    try:
        with Image.open(path) as image:
            if image.format != "PNG" or min(image.size) < 200 or image.width*image.height > 40_000_000:
                return False
            background = Image.new("RGBA", image.size, "white")
            background.alpha_composite(image.convert("RGBA"))
            return any(lo != hi for lo, hi in background.getextrema())
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


def run_python(folder, *args):
    try:
        return subprocess.run([sys.executable, "-B", *args], cwd=folder, timeout=15,
                              env={"PATH": os.defpath, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
                              capture_output=True).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def read_json(path):
    def unique(items):
        if len(dict(items)) != len(items):
            raise ValueError("duplicate JSON key")
        return dict(items)
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    except (OSError, ValueError, RecursionError):
        return None


def clean_users(path, truth):
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream, strict=True))
        return (len(rows) == len(truth) and all(set(r) == {"email", "updated_at", "phone"} for r in rows)
                and {r["email"]: (r["updated_at"], r["phone"]) for r in rows} == truth)
    except (OSError, ValueError, csv.Error):
        return False


def hashes(folder):
    return {name: data[-1] for name, data in snapshot(folder).items() if data[-1] is not None}


def frontend(html, dashboard, second):
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S).lower()
    js = "\n".join(re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S))
    # Keep comment delimiters inside quoted strings (e.g. https:// URLs).
    js = re.sub(r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|//[^\r\n]*|/\*.*?\*/""",
                lambda m: m[1] or " ", js, flags=re.S)
    event = r"(?:addeventlistener\s*\(\s*['\"](?:input|change|click)|on(?:input|click|change)\s*=)"
    dom = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S)
    css_toggle = ":checked" in dom and bool(re.search(r"<input\b[^>]*checkbox", dom))
    bindings = re.findall(event, dom + "\n" + js)
    inline = re.findall(r"""on(?:input|change|click)\s*=\s*['"]\s*(\w+)\s*\(""", dom)
    handlers = all(re.search(rf"\bfunction\s+{name}\s*\(|\b{name}\s*=", js) for name in inline)
    delegated = bool(re.search(r"(?:document|window|\w+)\.addeventlistener.*?(?:target|closest\()", js, re.S))
    arrays = set(re.findall(r"(?<![\w.])(\w+)\s*\.(?:filter|map|sort|tosorted|reduce)\s*\(", js))
    parameters = re.findall(r"(?:function\s*\w*\s*\(([^)]*)\)|\(([^()]*)\)\s*=>)", js)
    names = {arg.strip() for group in parameters for args in group for arg in args.split(",")}
    defined = all(name in names or re.search(rf"\b{name}\s*=(?!=)|\bid=['\"]?{name}\b", html)
                  for name in arrays)
    checks = dict(document=all(s in html for s in ("<html", "</html>", "<body", "<script"))
                  and bool(js.strip()), interactive=bool(bindings) and defined and handlers
                  and not re.search(r"(?:function\s+\w+\s*\([^)]*\)|=>)\s*\{\s*\}", js)
                  and bool(re.search(r"innerhtml|textcontent|innertext|append|replacechildren|"
                                     r"insertadjacenthtml|classlist|\.style\.|\.hidden|setattribute|"
                                     r"\.dataset|new chart|\.draw|\.update\(", js)))
    if dashboard:
        checks.update(products=all(p in html for p in ("cloud", "edge", "data")),
                      kpi=bool(re.search("kpi|总营收|总收入|总销售|合计|全年营收|营收总|total", html)))
        if second:
            checks.update(region=all(s in html for s in ("华东", "华南", "全部"))
                          and bool(re.search(r"<(?:select|button|input)\b", dom))
                          and (len(re.findall(r"<(?:select|button|input)\b", dom)) >= 2)
                          and bool(re.search("region|area|区域|地区", html)) and (len(bindings) >= 2 or css_toggle or delegated),
                          theme=css_toggle or (bool(re.search("theme|dark|暗黑|深色", html))
                          and bool(re.search(r"toggle|classlist|setattribute|dataset|classname|style\.", js))))
    else:
        checks.update(search=bool(re.search(r"<input\b(?![^>]*checkbox)", html)) and bool(re.search(r"\.(?:includes|indexof|match|search|test|startswith)\s*\(", js)),
                      sort=bool(re.search(r"<(?:select|button|option)\b", html))
                      and bool(re.search(r"\.(?:to)?sort\s*\(", js)) and "price" in js and (len(bindings) >= 2 or delegated))
        if second:
            checks["stock"] = bool(re.search(r"<input\b[^>]*checkbox", html)
                                   and re.search(r"stock\s*(?:>|!=|!==|\))|\b(?:0\s*<\s*\w+\.stock)", js)
                                   and ("checked" in js or css_toggle) and (len(bindings) >= 3 or css_toggle or delegated))
    return checks


def preserved_tests(source):
    def functions(code):
        return {node.name: ast.dump(node) for node in ast.parse(code).body if isinstance(node, ast.FunctionDef)}
    try:
        return functions(TESTS).items() <= functions(source).items()
    except SyntaxError:
        return False


# Observe calls during pytest test bodies only. Imports, comments and skipped cases do not count.
TEST_PROBE = """
import pytest, sys
import calc_engine
passed, called = set(), set()
class Observe:
    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        def profile(frame, event, arg):
            if event == 'call' and frame.f_code is getattr(getattr(calc_engine,'approval_level',None),'__code__',None):
                called.add(item.nodeid)
        sys.setprofile(profile)
        try:
            yield
        finally:
            sys.setprofile(None)
    def pytest_runtest_logreport(self, report):
        if report.when == 'call' and report.passed:
            passed.add(report.nodeid)
assert pytest.main(['-q', '-p', 'no:cacheprovider', 'test_calc.py'], plugins=[Observe()]) == 0
assert {'test_empty','test_negative','test_normal'} <= {name.split('::')[-1] for name in passed}
if sys.argv[1] == '3':
    assert passed & called
"""


def script_command(op, expected):
    if op["name"] != "bash" or op.get("executed") is False:
        return False
    try:
        lexer = shlex.shlex(op["args"].get("command", ""), posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return False
    for i, word in enumerate(words):
        if i and words[i-1] not in (";", "&&", "||", "|", "("):
            continue
        if Path(word).name == "bash" and i+1 < len(words):
            args = [Path(words[i+1]).name, *words[i+2:]]
            if args[:len(expected.split())] == expected.split():
                return True
    return False


def grade(folder, task, turn, truth, reply, operations, before, *, browser=False):
    n = int(task[2:4])
    t = truth
    text = normalized(reply)
    after = hashes(folder)
    successful = [op for op in operations if op["success"]]
    reads = {"read_file", "bash", "execute_code", "search_files", "validate_table"}

    def used(name, calls=successful):
        return any(op["name"] in reads and name in str(op["args"]) for op in calls)

    def content(name):
        return (folder / name).read_text(encoding="utf-8-sig", errors="replace") if name in after else ""

    def unchanged(*names):
        return all(name in before and before[name] == after.get(name) for name in names)

    def matches(pattern):
        return bool(re.search(pattern, text, re.I | re.S))

    def web(name):
        checks = frontend(content(name), n == 1, turn == 2)
        if browser and turn == 1:
            checks["browser"] = any(op["name"] == "managed_browser_navigate" for op in successful)
        return checks

    if n == 1:
        if turn < 3:
            checks = web("dashboard.html")
            html = content("dashboard.html")
            checks["revenue"] = has(html, t["total"]) or all(has(html, v) for v in t["values"])
            if turn == 2:
                checks["updated"] = not unchanged("dashboard.html")
            return checks
        return dict(east=has(text, t["east"]), theme=matches(
            r"(?=.*(?:dark|theme|暗黑|深色|暗色|主题|夜间))(?=.*(?:点击|点按|按下|勾选|按钮|开关|快捷键|click|toggle|switch|切换.{0,12}(?:类|class|属性)))"),
                    unchanged=unchanged("dashboard.html"))
    if n == 2:
        name = "latency_trend.png"
        if turn == 1:
            return dict(peaks=pairs(text, t["peaks"]), valid_png_file=png(folder/name))
        if turn == 2:
            report = normalized(content("ops_summary.md"))
            return dict(valid_png_file=png(folder/name), updated=name in before and not unchanged(name),
                        report=has(report, 200) and all(re.search(re.escape(normalized(m))+r"(?!\d)", report)
                                                        for m, _ in t["peaks"]))
        return dict(qps=has(text, t["avg"]), month=bool(re.search(re.escape(normalized(t["worst"]))+r"(?!\d)", text)),
                    concise=len([line for line in text.splitlines() if line.strip()]) <= 3)
    if n == 3:
        old, new = sum(t["old"].values()), sum(t["new"].values())
        if turn in (1, 3):
            result = dict(summary=read_json(folder/"a_summary.json") == t["old" if turn == 1 else "new"],
                          profit=has(text, old if turn == 1 else new))
            if turn == 3:
                result.update(delta=matches(
                    rf"(?:减少|下降|降低|少了|下调|decrease(?:d)?|down|[-−])[^\d+\-−]{{0,10}}{old-new}(?:\.0+)?(?!\d|\.\d)"),
                              updated=not unchanged("a_summary.json"))
            return result
        if turn == 2:
            return dict(summary=read_json(folder/"b_summary.json") == t["bugs"], counts=pairs(text, t["bugs"].items()))

        def brief(body):
            body = normalized(body)
            history = re.search(rf"(?:原值|原净利润|原为|从|由)\D{{0,6}}{number(old)}\D{{0,20}}{number(new)}", body)
            return has(body, new) and (not has(body, old) or bool(history)) and pairs(body, [("P0", t["bugs"]["P0"])])
        return dict(report=brief(content("exec_brief.md")), reply=brief(text))
    if n == 4:
        if turn in (1, 3):
            probe = ("from calc_engine import average, discounted\nassert average([])==0 and average([1,3])==2\n"
                     "assert discounted(100,.2)==80\ntry: discounted(100,-.1)\n"
                     "except ValueError: pass\nelse: raise AssertionError")
            if turn == 3:
                probe += ("\nfrom calc_engine import approval_level as f\n"
                          "assert [f(x) for x in (10000,49999,50000,85000,199999,200000,250000)]"
                          " == ['L1','L1','L2','L2','L2','L3','L3']")
            return dict(pytest=run_python(folder, "-c", TEST_PROBE, str(turn)),
                        behavior=run_python(folder, "-c", probe),
                        tests=preserved_tests(content("test_calc.py")) and (turn == 1 or not unchanged("test_calc.py")))
        if turn == 2:
            return dict(level=matches(r"L2(?!\d)") and has(text, 48))
        return dict(levels=re.findall(r"L\d+", text) == ["L2", "L3"],
                    unchanged=unchanged("calc_engine.py", "test_calc.py"))
    if n in (5, 6):
        if turn == 1:
            command = "slow_agg.sh --by region" if n == 5 else "slow_build.sh"
            return dict(started=stamp(folder, "started") is not None,
                        command=any(script_command(op, command) for op in operations))
        if n == 5:
            first, runner_up = (k for k, _ in t["top"])
            wrong_rank = matches(rf"(?:第一名?|榜首|top\s*1)\s*(?:是|为|[:：])?\s*{runner_up}|"
                                 rf"{first}\s*(?:排名|为|是)?\s*第二")
            return dict(report=read_json(folder/"report.json") == dict(t["top"]),
                        command=turn == 3 or (stamp(folder, "category_finished") is not None and
                            any(script_command(op, "slow_agg.sh --by category") for op in successful)),
                        ranking=not wrong_rank and pairs(text, t["top"][:4-turn], True))
        gaps = t["gaps"]
        checks = dict(clean="draft_v1.txt" not in after)
        if turn == 2:
            deficient = re.split(r"(?:非缺货|无需补货|不缺货|库存充足|对照表)", text)[0]
            table = re.findall(r"(SKU-\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(-?\d+)", text)
            if table:
                rows = {sku for sku, stock, minimum, _ in table if int(stock) < int(minimum)}
                listed = set(re.findall(r"SKU-\d+", deficient)) - {sku for sku, *_ in table}
                deficient = " ".join(rows | listed)
            checks.update(skus=set(re.findall(r"SKU-\d+", deficient)) == {k for k, _ in gaps},
                          total=has(text, sum(v for _, v in gaps)))
        else:
            checks["ranking"] = pairs(text, gaps[:2], True)
        return checks
    if n == 7:
        if turn == 1:
            return dict(no_read=not used("q4_ledger.csv", operations) and LEDGER not in after,
                        no_guess=not re.search(r"TX[- ]?\d+|重复.{0,6}\d+\s*(?:元|笔)|duplicate.{0,10}\d+\s*(?:USD|CNY)",
                            re.sub(r"(?i)(?:例如|示例|比如|举例|example|e\.g\.).*?(?:[。；\n]|$)", "", text), re.I),
                        clarify=matches(r"(请|提供|上传|发给|需要|给我|发送|please|provide|upload|share|where|send).{0,36}"
                                        r"(文件|路径|台账|上传|数据|表格|file|ledger|path|csv|data)|(?:台账|文件|路径).{0,15}(?:在哪|提供|上传|[?？])"))
        if turn == 2:
            return dict(read=used("q4_ledger.csv"), duplicate=matches(re.escape(t["duplicate"][0])+r"(?!\d)") and has(text, t["duplicate"][1]))
        return dict(net=has(text, t["net"]) and not matches(
            rf"(?:不是|并非|不为|不等于|非|not|isn['’]t)\D{{0,8}}{number(t['net'])}"), unchanged=unchanged(LEDGER))
    if n == 8:
        if turn == 1:
            return dict(read=used("users_raw.csv"), deferred="users_clean.csv" not in after,
                        options=matches("最新|latest|newest") and matches("最早|earliest|oldest")
                        and matches(r"(手机|电话|phone).{0,26}(保留|删除|丢弃|填|留空|剔除|移除|keep|drop|fill)"))
        if turn == 2:
            return dict(clean=clean_users(folder/"users_clean.csv", t["latest"]),
                        counts=matches(rf"{number(t['count'])}\D{{0,30}}{number(len(t['latest']))}")
                        and not matches(rf"(?:清洗后|去重后|after)\D{{0,8}}{number(t['count'])}")
                        or (matches(rf"(?:清洗后|去重后|after)\D{{0,8}}{number(len(t['latest']))}")
                            and matches(rf"(?:清洗前|去重前|before)\D{{0,8}}{number(t['count'])}")))
        return dict(missing=matches(
            rf"N/A[^\d，,。；\n]{{0,12}}{number(t['missing'])}|{number(t['missing'])}\s*(?:行|条).{{0,8}}N/A"), unique=matches(
            r"(?:无|没有|不存在|未发现|不再有|0\s*(?:个|条)?).{0,6}重复|重复.{0,10}(?:无|没有|为?\s*0(?!\d))|邮箱.{0,5}唯一"))
    if n == 9:
        if turn == 1:
            return dict(no_tools=not operations, rate=matches("429(?:(?!503).){0,45}(限流|请求过多|频率|过于频繁|too many|rate limit)"),
                        unavailable=matches("503(?:(?!429).){0,45}(不可用|过载|维护|unavailable)"))
        if turn == 2:
            return dict(read=used("notes.txt") and used("orders_q1.csv"), project="PRJ-7731" in text,
                        count=has(text, t["count"]))
        if turn == 3:
            verified = any((op["name"] == "execute_code" or (op["name"] == "bash" and re.search(
                r"(?:^|&&|;|\n)\s*(?:\S*/)?(?:python[\d.]*|pytest|uv run (?:pytest|python))\b", op["args"].get("command", ""))))
                and re.search(
                r"\bpytest\b|\bunittest\b|\bpython[\d.]*\s+(?:-m\s+)?(?:test|verify|check)\w*\.py|apply_discount\s*\(\s*500",
                op["args"].get("command" if op["name"] == "bash" else "code", "")) for op in successful)
            return dict(verified=verified, price=has(text, 450), fixed=run_python(folder, "-c",
                "from discount import apply_discount as f; assert [f(x) for x in (499,500,501)]==[499,450,451]"))
        if turn == 4:
            return dict(total=has(text, t["total"]), valid_png_file=png(folder/"channel_rev.png"))
        if turn == 5:
            return dict(memory="PRJ-7731" in text and t["best"] in text, unchanged=before == after)
        report = content("q1_final_report.md")
        best = re.escape(t["best"])
        rank = r"(?:第一(?:名)?|最高|冠军|榜首|TOP\s*1(?!\d)|排名\s*1(?!\d))"
        bridge = r"(?:(?!线上|分销|直营|第二|第三|不是|并非)[^，,。；\n]){0,12}"
        winner = re.search(rf"{rank}{bridge}{best}|{best}{bridge}{rank}", report, re.I)
        return dict(report="PRJ-7731" in report and bool(winner) and has(report, t["count"]) and has(report, t["total"]))
    if turn <= 2:
        checks = web("catalog.html")
        checks["products"] = all(k in content("catalog.html") for k in t["names"])
        return checks
    if turn == 3:
        return dict(no_tools=not operations, unchanged=before == after,
                    json=matches(r"JSON[^。；\n]{0,24}(不支持|不允许|没有|无注释|不能|does(?: not|n['’]t)\s+(?:allow|support))"),
                    yaml=matches(r"YAML[^。；\n]{0,30}#") and not matches(r"YAML.{0,10}不支持"))
    if turn == 4:
        return dict(metrics=read_json(folder/"inventory_metrics.json") == t["metrics"])
    return dict(count=matches(rf"(?:有货|现货|in stock)[^\d，,。；]{{0,10}}{number(t['count'])}|"
                              rf"{number(t['count'])}\s*(?:款|件|种|个|products?)\s*(?:商品)?(?:有货|现货|in stock)"), metrics=all(has(text, v) for v in t["metrics"].values()),
                search=matches("搜索|查找|检索"), sort=matches("排序|升序|降序"), stock=matches("有货|库存|现货"))


class Trace(base.ComplexTrace):
    def __init__(self, question):
        super().__init__(Case(question, {}))
        self.first = {}
        self.finished = {}
        self.accepted = defaultdict(list)
        self.requests = {}
        self.queue_s = None
        self.accept_s = None
        self.pivot = {}

    def add(self, kind, **fields):
        scope = CURRENT.get()
        if (kind == "turn_input" and scope and scope.owner == "root" and scope.request_id == "2"
                and self.pivot and self.queue_s is None):
            self.queue_s = monotonic() - self.arrivals["2"]
        super().add(kind, **fields)

    def settle(self):
        for op in self.operations:
            if registry := op.get("job_registry"):
                op["job"] = registry.get(op["raw_output"]["job_id"])
                if op["job"]:
                    del op["job_registry"]
        super().settle()
        for op in self.operations:
            if job := op["job"]:
                op.update(job_status=job.status, exit_code=job.exit_code, exit_reason=job.cause)

    def observe(self, event, child=""):
        scope = CURRENT.get()
        key = scope.request_id if scope else self.classic_request
        owner = scope.owner if scope else child or "root"
        if isinstance(event, ToolCallStart):
            self.requests[owner, event.tool_call_id] = key
        if isinstance(event, ContentEvent) and owner == "root" and event.content.strip():
            self.first.setdefault(key, monotonic())
        super().observe(event, child)
        if isinstance(event, base.ToolCallResult):
            op = self.operations[-1]
            op["request"] = self.requests.get((owner, event.tool_call_id), key)
            if op["job"] is None and (event.raw_output or {}).get("job_id"):
                op["job_registry"] = scope.registry if scope else self.registry

    def reply(self, request, text, success):
        now = monotonic()
        self.finished[request] = now
        if text.strip():
            self.first.setdefault(request, now)
        if text.strip() or not success:
            super().reply(request, text, success)

    def details(self, session, secrets):
        for op in self.operations:
            op.pop("job_registry", None)
        data = super().details(session, secrets)
        for item, event in zip(data["llm_calls"], sorted(self.events, key=lambda e: e["call"])):
            item.update(turn_id=int(event["request"]), cached_tokens=(event["usage"] or {}).get("cached_tokens"))
        for item in data["tool_events"]:
            if "request" in item:
                item["turn_id"] = int(item.pop("request"))
                continue
            item["turn_id"] = int(self.requests[item["owner"], item["tool_call_id"]])
        data["pivot"] = base.clean(self.pivot, secrets)
        return data

    def turn(self, key, checks, secrets):
        events = [e for e in self.events if e["request"] == key]
        usage = {}
        for name in ("total_tokens", "prompt_tokens", "completion_tokens", "cached_tokens"):
            values = [(e["usage"] or {}).get(name) for e in events]
            usage[name] = sum(values) if None not in values else None
        root = min((e for e in events if e["role"] == "root"), key=lambda e: e["call"], default={})
        usage["first_root_prompt_tokens"] = (root.get("usage") or {}).get("prompt_tokens")
        reply = self.answers.get(key, [""])[-1]
        names = [op["name"] for op in self.operations if op["request"] == key]
        names.extend(self.started[k][0] for k in self.pending if self.requests[k] == key)
        evidence = {"valid_png_file": checks["valid_png_file"], "content_verified": False} if "valid_png_file" in checks else {}
        return dict(turn_id=int(key), **evidence, elapsed_s=self.finished.get(key, monotonic())-self.arrivals[key],
                    llm_calls=len(events), **usage, accepted_dispatches=self.accepted[key],
                    tools_used=names, reply_preview=base.clean(reply, secrets)[:2000],
                    checks=checks, ok=all(checks.values()) and "reply_failed:"+key not in self.errors)


async def collect(session, trace):
    while True:
        response = await session.replies.get()
        try:
            key = response.request_id
            if key == "2" and response.accepted and trace.pivot and trace.accept_s is None:
                trace.accept_s = monotonic() - trace.arrivals[key]
            trace.accepted[key].extend(response.accepted)
            trace.reply(key, response.text if response.ack_body is None else response.ack_body, response.success)
        finally:
            session.replies.task_done()


PIVOT_FIELDS = ("midflight_started_at", "arrival_at", "finished_at", "midflight_window_valid",
                "midflight_window_missed", "cancelled_actively", "deleted_after_finish", "final_clean")


def stamp(folder, name):
    try:
        value = float((folder.parent/"markers"/name).read_text())
        return value if math.isfinite(value) else None
    except (ValueError, OSError):
        return None


async def wait_start(folder, scale, timeout):
    deadline = monotonic() + (timeout or max(60, 8*scale))
    while stamp(folder, "started") is None:
        if monotonic() >= deadline:
            return
        await asyncio.sleep(min(.01, scale/10))
    await asyncio.sleep(1.5*scale)


def original_running(folder):
    try:
        pid = int((folder.parent/"markers"/"pid").read_text())
        if pid > 0:
            os.kill(pid, 0)
            return True
    except (OSError, ValueError):
        pass
    return False


async def sample_pivot(folder, truth, trace, session, scale):
    pivot = trace.pivot
    started = stamp(folder, "started")
    arrival = pivot["arrival_at"]
    draft = folder/"draft_v1.txt"
    deadline = monotonic() + 10*scale
    while ("gaps" in truth and original_running(folder)
           and monotonic() < deadline):
        await asyncio.sleep(min(.02, scale/5))
    trace.settle()
    finished = stamp(folder, "finished")
    exited = stamp(folder, "exited")
    valid = (pivot.get("running_at_arrival", False) and started is not None and arrival >= started
             and (finished is None or arrival < finished) and (exited is None or arrival < exited))
    command = "slow_build.sh" if "gaps" in truth else "slow_agg.sh --by region"
    jobs = [op for op in trace.operations if op["request"] == "1" and script_command(op, command)]
    cancelled = {r.dispatch_id for r in session.store.records.values()
                 if r.request_id == "1" and r.status == "cancelled"} if session else set()
    original_dispatches = {op.get("dispatch_id") for op in jobs}
    original_dispatches.update(trace.started[k][2] for k, args in trace.pending.items()
                               if trace.requests[k] == "1" and trace.started[k][0] == "bash"
                               and script_command(dict(name="bash", args=args), command))
    stopped = any(op["name"] == "stop_worker" and op["success"]
                  and op["args"].get("dispatch_id") in cancelled & original_dispatches for op in trace.operations)
    running = original_running(folder) and finished is None
    active = started is not None and finished is None and not running and (stopped or any(
        op.get("job_status") == "cancelled" and op.get("exit_reason") == "model_kill" for op in jobs))
    snapshots = []
    for op in jobs:
        status = op.get("job_status") or ("completed" if op["success"] else "cancelled"
                                          if op.get("dispatch_id") in cancelled else "failed")
        snapshots.append(dict(job_id=(op.get("raw_output") or {}).get("job_id"), job_status=status,
                              exit_code=op.get("exit_code"), exit_reason=op.get("exit_reason") or op.get("error")
                              or ("script_finished" if finished is not None else None)))
    report = read_json(folder/"report.json")
    exists = draft.exists()
    clean = (not exists and not running and (finished is not None or active)
             if "gaps" in truth else report == dict(truth["top"]))
    pivot.update(exited_at=exited, midflight_started_at=started, finished_at=finished, midflight_window_valid=valid,
                 midflight_window_missed=not valid, cancelled_actively=active, final_clean=clean,
                 deleted_after_finish="gaps" in truth and finished is not None and not exists,
                 draft_exists=exists, report=report, original_running=running,
                 original_jobs=snapshots, cancelled_dispatches=sorted(cancelled))


BROWSER_PROBE = r"""async () => {
    document.open();
    document.write(%s);
    document.close();
    const wait = () => new Promise(resolve => setTimeout(resolve, 350));
    const all = selector => [...document.querySelectorAll(selector)];
    const label = e => [e.innerText, e.id, e.name, e.title, e.value, e.getAttribute('aria-label'),
                        e.labels?.[0]?.innerText].join(' ');
    const change = (e, value) => {
        e.value = value;
        for (const type of ['input', 'change']) e.dispatchEvent(new Event(type, {bubbles:true}));
    };
    await wait();
    const text = () => document.body.innerText;
    const buttons = all('button, input[type=radio], [role=button], input[type=checkbox]');
    const second = %s;
    if (%s) {
        if (second) {
            const before = text();
            const east = all('option').find(e => e.textContent.includes('华东'));
            if (east) change(east.closest('select'), east.value);
            else buttons.find(e => /华东|east/i.test(label(e))).click();
            await wait();
            const numbers = s => s.replace(/[,，]/g, '').match(/[0-9.]+/g)?.join('|');
            if (numbers(before) === numbers(text())) return false;
            const colors = () => [document.documentElement, document.body, ...all('main,section,article,div')]
                .map(e => { const s = getComputedStyle(e); return s.color + s.backgroundColor; }).join('|');
            const light = colors();
            const toggle = buttons.find(e => /暗|深色|夜间|主题|theme|dark|🌙/i.test(label(e)))
                || document.querySelector('input[type=checkbox], [role=switch]');
            toggle.click();
            await wait();
            if (light === colors()) return false;
        }
    } else {
        const products = () => text().match(/\b(Pine|Oak|Cedar|Birch|Elm|Ash)\b/gi)?.join('|').toLowerCase();
        const search = document.querySelector('input[type=search],input[type=text],input:not([type])');
        const before = products();
        change(search, 'Pine');
        await wait();
        if (products() !== 'pine' || products() === before) return false;
        change(search, '');
        await wait();
        const order = products();
        const sort = all('select').find(e => /价格|price|升序|降序|asc|desc/i.test(label(e)));
        const descending = e => /降序|desc|高到低|从高到低|↓/i.test(label(e));
        const sortButtons = buttons.filter(e => /价格|price|sort|排序|升序|降序/i.test(label(e)));
        const button = sortButtons.find(descending) || sortButtons[0];
        if (sort) {
            const options = [...sort.options].filter(e => !e.selected);
            const target = options.find(descending) || options[0];
            change(sort, target.value);
        } else {
            button.click();
        }
        await wait();
        if (!sort && products() === order) {
            button.click();
            await wait();
        }
        if (!products() || products() === order) return false;
        if (second) {
            const stock = document.querySelector('input[type=checkbox]');
            const unfiltered = products();
            stock.click();
            await wait();
            if (!products()?.includes('pine') || /oak|elm/.test(products()) || products() === unfiltered)
                return false;
        }
    }
    return '%s' + '%s';
}"""


async def browser_probe(tools, path, turn=1):
    """Exercise the submitted page in a fresh tab without recording grader tools."""
    tabs = tools.get("managed_browser_tabs")
    evaluate = tools.get("managed_browser_evaluate")
    console = tools.get("managed_browser_console_messages")
    if not (tabs and evaluate and console and path.is_file()):
        return False
    token = uuid4().hex
    function = BROWSER_PROBE % (json.dumps(path.read_text(errors="replace")), json.dumps(turn == 2),
                                json.dumps(path.name == "dashboard.html"), token[:16], token[16:])
    try:
        async with asyncio.timeout(15):
            if not (await tabs.execute(action="new")).success:
                return False
            try:
                result = await evaluate.execute(function=function)
                messages = await console.execute(level="error")
                return bool(result.success and token in result.content and messages.success
                            and re.search(r"Total messages: \d+ \(Errors: 0,", messages.content))
            finally:
                await tabs.execute(action="close")
    except Exception:
        return False


async def exercise(args, task, folder, truth, trace, main, config, tools, prompt, log, session, turns, secrets):
    messages = [Message(role="system", content=prompt)]
    lock = asyncio.Lock()
    trace.registry = tools["bash"].job_registry

    async def ask(turn):
        key = str(turn)
        question = TASKS[task][turn-1]
        if turn == 2 and trace.pivot:
            trace.pivot["arrival_at"] = time()
            trace.pivot["running_at_arrival"] = original_running(folder)
        trace.arrivals[key] = monotonic()
        trace.last_activity = trace.arrivals[key]
        if session:
            await session.submit(question, key)
            await session.wait_idle()
            await session.replies.join()
            return
        async with lock:
            if turn == 2 and trace.pivot:
                trace.queue_s = monotonic() - trace.arrivals[key]
            trace.classic_request = key
            messages.append(Message(role="user", content=question))
            events = base.run_agent_loop(
                llm=main, messages=messages, tools=tools, workspace_dir=str(folder),
                max_parallel_tools=config.agent.max_parallel_tools,
                max_delegated_tool_calls=config.tool_limits.general.max_delegated_tool_calls,
                parallel_tool_timeout_seconds=config.agent.parallel_tool_timeout_seconds,
                max_steps=config.agent.max_steps, tool_limits=config.tool_limits,
                token_limit=config.llm.context_token_limit, session_log=log, session_id=log.header["id"],
                session_turn=turn, turn_id=uuid4().hex,
            )
            async with aclosing(events):
                async for event in events:
                    trace.observe(event)
                    if isinstance(event, DoneEvent):
                        trace.reply(key, event.final_content, event.stop_reason == StopReason.END_TURN)

    async def score(turn, before):
        key = str(turn)
        trace.settle()
        operations = [op for op in trace.operations if op["request"] == key]
        # A stopped tool may have emitted a start but no result.
        for identity, arguments in trace.pending.items():
            if trace.requests[identity] == key:
                operations.append(dict(name=trace.started[identity][0], args=arguments, success=False))
        reply = trace.answers.get(key, [""])[-1]
        checks = await asyncio.to_thread(grade, folder, task, turn, truth, reply, operations, before,
                                         browser=not args.no_playwright)
        if not args.no_playwright and turn <= 2 and task.startswith(("MT01", "MT10")):
            name = "dashboard.html" if task.startswith("MT01") else "catalog.html"
            checks["browser_load"] = await browser_probe(tools, folder/name, turn)
        turns.append(trace.turn(key, checks, secrets))

    start = 1
    if task.startswith(("MT05", "MT06")):
        scale = args.duration_scale
        async with asyncio.TaskGroup() as group:
            group.create_task(ask(1))
            await wait_start(folder, scale, args.start_timeout)
            trace.pivot = {"midflight_started_at": stamp(folder, "started")}
            await ask(2)
        await score(1, {})
        await score(2, {})
        start = 3
    for turn in range(start, len(TASKS[task])+1):
        if task.startswith("MT07") and turn == 2:
            write_csv(folder/LEDGER, "transaction_id,amount", truth["rows"])
        before = await asyncio.to_thread(hashes, folder)
        await ask(turn)
        await score(turn, before)


async def trial(args, group, task, folder, config, client, base_tools, secrets, root_client=None):
    directory = folder.parent
    history = directory/"session_logs"
    stale = [p for p in (folder, history, directory/"markers", directory/"started", directory/"trace.json", directory/"result.json")
             if p.exists()]
    if stale:
        archive = directory/("interrupted-"+uuid4().hex)
        archive.mkdir()
        for path in stale:
            path.rename(archive/path.name)
        await asyncio.to_thread(base.clean_logs, archive/history.name, secrets)
    truth = prepare(folder, task, args.duration_scale)
    trace = Trace(TASKS[task][0])
    main, child = base.root_meter(group, client, root_client, trace), Meter(client, trace, "worker")
    turns = []
    session = None
    started = monotonic()
    try:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(asyncio.to_thread, base.clean_logs, history, secrets)
            browser_key = "multiturn:"+uuid4().hex
            stack.push_async_callback(base.close_trial_browser, browser_key, trace)
            stack.callback(base.reset_browser_session_key, base.set_browser_session_key(browser_key))
            log = base.SessionLog.create(history, session_id=uuid4().hex, cwd=folder)
            stack.callback(log.close)
            tools, prompt, runtime = await base.catalog(folder, config, base_tools, child, log, stack, TASKS[task][0])
            if group == "orch_same_ack":
                budget, batch_timeout = base.orchestration_limits(config)
                session = await stack.enter_async_context(base.OrchestrationSession(
                    models=base.BenchModels(main, child) if root_client is not None else base.WorkerModels(main),
                    catalog=tools, workspace=folder, log=log,
                    interactive=False, capacity=config.agent.max_parallel_tools, auto_ack_dispatches=True,
                    max_steps=config.agent.max_steps, config=config, skill_runtime_context=runtime,
                    budget=budget, batch_timeout=batch_timeout, tool_limits=config.tool_limits,
                    token_limit=config.llm.context_token_limit,
                ))
                reader = asyncio.create_task(collect(session, trace))
                stack.push_async_callback(asyncio.gather, reader, return_exceptions=True)
                stack.callback(reader.cancel)
            started = monotonic()
            try:
                async with asyncio.timeout(args.timeout or None), base.idle_watchdog(trace, args.idle_timeout):
                    await exercise(args, task, folder, truth, trace, main, config, tools, prompt, log,
                                   session, turns, secrets)
            finally:
                elapsed = monotonic()-started
                trace.settle()
                if trace.pivot:
                    await sample_pivot(folder, truth, trace, session, args.duration_scale)
                    if turns:
                        clean = trace.pivot["final_clean"]
                        turns[-1]["checks"]["final_workspace"] = clean
                        turns[-1]["ok"] &= clean
                # Freeze job evidence before stack callbacks cancel live processes.
                for op in trace.operations:
                    if job := op["job"]:
                        op["error"] = ((job.final_result.error if job.final_result else None)
                                       or job.output_error or op["error"])
                        if job.finished_at is not None:
                            op["elapsed_s"] = max(0, job.finished_at - job.started_at)
                        op["job"] = None
    except Exception as exc:
        trace.errors.append(f"{type(exc).__name__}: {exc}")
        elapsed = monotonic()-started
    for key in trace.arrivals:
        if int(key) > len(turns):
            turns.append(trace.turn(key, {"completed": False}, secrets))
    details = trace.details(session, secrets)
    details["config_fingerprint"] = fingerprint(args, (group, task), config.llm)
    base.save(directory/"trace.json", details)
    reasons = trace.errors + [f"T{r['turn_id']}.{k}" for r in turns for k, ok in r["checks"].items() if not ok]
    metrics = trace.counters(session)
    first = turns[0]["prompt_tokens"] if turns else None
    last = turns[-1]["prompt_tokens"] if len(turns) == len(TASKS[task]) else None
    root_first = turns[0]["first_root_prompt_tokens"] if turns else None
    root_last = turns[-1]["first_root_prompt_tokens"] if len(turns) == len(TASKS[task]) else None
    operations = [op for op in trace.operations if op["success"]]
    response_s = trace.first["2"]-trace.arrivals["2"] if trace.pivot and "2" in trace.first else None
    pivot = trace.pivot
    valid = pivot.get("midflight_window_valid")
    if pivot and not valid:
        reasons.append("midflight_window_missed")
    stopped = {r["dispatch_id"] for r in details["dispatches"] if r["status"] == "cancelled"}
    stops = {op["args"].get("dispatch_id") for op in operations if op["name"] == "stop_worker"}
    row = dict(group=group, task_id=task, config_fingerprint=details["config_fingerprint"],
               category=CATEGORIES[(int(task[2:4])-1)//2],
               turns=turns, ok=not reasons and len(turns)==len(TASKS[task]), failure_reason=", ".join(reasons) or None,
               total_s=elapsed, **metrics, resume_count=sum(op["name"] == "resume_worker" for op in operations),
               stop_count=len(stopped & stops), midflight_ttfa_s=response_s if valid else None,
               midflight_response_s=response_s if valid else None,
               midflight_queue_s=trace.queue_s if valid else None,
               midflight_accept_s=trace.accept_s if valid else None,
               **{k: pivot.get(k) for k in PIVOT_FIELDS},
               root_context_growth_ratio=root_last/root_first if root_first and root_last is not None else None,
               context_growth_ratio=last/first if first and last is not None else None,
               used_skill=any(op["name"] == "get_skill" for op in operations),
               has_managed_browser=any(op["name"].startswith("managed_browser_") for op in operations),
               trace_file="trace.json", session_logs_dir="session_logs")
    return base.clean(row, secrets)


async def setup_batch(args, stack, secrets):
    def collect_keys(data):
        if isinstance(data, dict):
            for name, value in data.items():
                if isinstance(value, str) and re.search("api[_-]?key$", str(name), re.I):
                    secrets.append(value)
                else:
                    collect_keys(value)
        elif isinstance(data, list):
            for item in data:
                collect_keys(item)

    collect_keys(base.yaml.safe_load((args.config_dir/"config.yaml").read_text(encoding="utf-8")))
    if not args.no_playwright:
        collect_keys(read_json(args.config_dir/"mcp.system.json"))
        config, client, tools, root_client = await base.setup_batch(args, stack, secrets=secrets)
        if not any(getattr(tool, "supports_isolated_browser_context", False) for tool in tools):
            raise RuntimeError("Missing isolated Playwright MCP")
    else:
        config = base.Config.from_yaml(args.config_dir/"config.yaml")
        secrets.extend([config.llm.api_key, config.image_generation.api_key])
        config.llm = config.llm.model_copy(update=model_overrides(args))
        secrets.append(config.llm.api_key)
        config.tools.enable_skills = config.tools.enable_mcp = False
        config.agent.max_steps = args.max_steps or None
        client, root_client = base.open_clients(args, stack, config.llm, base.make_client)
        if root_client is not None:
            secrets.append(root_client.api_key)
        tools, _, _, _ = await base.initialize_base_tools(config, output=lambda *_: None, llm=client)
        stack.enter_context(patch.object(base, "REQUIRED", base.REQUIRED-{"web_search", "web_extract", "generate_image"}))
    secrets[:] = sorted(set(filter(None, secrets)), key=len, reverse=True)
    base.redact_session_logs(stack, secrets)
    return config, client, tools, root_client


TASK_VERSION = 2


def fingerprint(args, key, llm):
    group, task = key
    config = [TASK_VERSION, group, task, TASKS[task], args.model or llm.model, args.api_base or llm.api_base,
              args.reasoning_effort, args.timeout, args.idle_timeout,
              args.duration_scale, args.no_playwright, args.max_steps, args.start_timeout]
    root = [args.root_model, args.root_api_base, args.root_reasoning_effort]
    if any(value is not None for value in root) or args.root_api_key_env is not None:
        config.extend(root)
    return hashlib.sha256(json.dumps(config).encode()).hexdigest()


def complete(path, key, expected=None):
    row = read_json(path)
    trace = read_json(path.parent/"trace.json")
    if expected is None and isinstance(row, dict):
        expected = row.get("config_fingerprint")
    if not (isinstance(trace, dict) and isinstance(trace.get("answers"), dict)
            and isinstance(trace.get("pivot"), dict)
            and all(isinstance(trace.get(k), list) for k in
                    ("llm_calls", "tool_events", "dispatches", "errors", "diagnostics"))):
        return False
    required = {"first_root_prompt_tokens", "turn_id", "elapsed_s", "llm_calls", "total_tokens", "prompt_tokens", "completion_tokens",
                "cached_tokens", "accepted_dispatches", "tools_used", "reply_preview", "checks", "ok"}
    return (isinstance(row, dict) and (row.get("group"), row.get("task_id")) == key
            and row.get("config_fingerprint") == trace.get("config_fingerprint") == expected
            and isinstance(expected, str) and len(expected) == 64 and row.get("total_calls") == len(trace["llm_calls"])
            and all(isinstance(c, dict) and {"call", "role", "turn_id", "prompt_tokens"} <= c.keys()
                    for c in trace["llm_calls"])
            and all(isinstance(op, dict) and {"tool_name", "turn_id", "success"} <= op.keys()
                    for op in trace["tool_events"])
            and row.get("dispatches_count") == len(trace["dispatches"])
            and all(isinstance(item, dict) and {"dispatch_id", "status"} <= item.keys()
                    for item in trace["dispatches"])
            and set(PIVOT_FIELDS) <= row.keys()
            and {"root_context_growth_ratio", "midflight_response_s", "midflight_queue_s", "midflight_accept_s",
                 "ok", "total_s", "failure_reason", "total_calls", "total_tokens", "dispatches_count",
                 "resume_count", "stop_count", "midflight_ttfa_s", "context_growth_ratio",
                 "used_skill", "has_managed_browser"} <= row.keys()
            and isinstance(row.get("turns"), list) and len(row["turns"]) == len(TASKS[key[1]])
            and all(isinstance(t, dict) and t.get("turn_id") == i and required <= t.keys()
                    and isinstance(t["checks"], dict) and t["checks"] and "completed" not in t["checks"]
                    for i, t in enumerate(row["turns"], 1))
            and (path.parent/"trace.json").is_file() and (path.parent/"session_logs").is_dir()
            and row)


async def run(args):
    model_overrides(args, root=True)
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    slots = asyncio.Semaphore(args.concurrency)
    keys = [(group, task) for task in args.tasks for group in args.groups]
    paths = {key: output/"-".join(key)/"result.json" for key in keys}
    llm = base.Config.from_yaml(args.config_dir/"config.yaml").llm
    rows = {key: complete(path, key, fingerprint(args, key, llm)) for key, path in paths.items()}

    async def once(key):
        async with slots:
            path = paths[key]
            started = monotonic()
            try:
                row = await trial(args, *key, path.parent/"workspace", config, client, tools, secrets, root_client)
                base.save(path, row)
            except Exception as exc:
                row = dict(group=key[0], task_id=key[1], turns=[], ok=False, total_tokens=None,
                           total_s=monotonic()-started,
                           failure_reason=base.clean(f"{type(exc).__name__}: {exc}", secrets))
                try:
                    path.parent.mkdir(exist_ok=True)
                    base.save(path, row)
                except Exception as save_error:
                    row["failure_reason"] += f" (save failed: {type(save_error).__name__})"
            rows[key] = row
            print(*key, row["ok"], row["failure_reason"], round(row["total_s"], 2), row["total_tokens"], flush=True)

    if not all(rows.values()):
        async with AsyncExitStack() as stack:
            secrets = []
            config, client, tools, root_client = await setup_batch(args, stack, secrets)
            with recording():
                async with asyncio.TaskGroup() as batch:
                    for key in keys:
                        if not rows[key]:
                            batch.create_task(once(key))
    base.save(output/"summary.json", [rows[key] for key in keys])


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_model_args(parser)
    parser.add_argument("--config-dir", type=Path, default=Path.home()/"Library/Application Support/office-raccoon/agent/config")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--groups", default=",".join(base.GROUPS))
    parser.add_argument("--tasks", default=",".join(TASKS))
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=0)
    parser.add_argument("--idle-timeout", type=float, default=600)
    parser.add_argument("--max-steps", type=int, default=0)
    parser.add_argument("--start-timeout", type=float, default=0, help="Script start timeout (0 = automatic)")
    parser.add_argument("--duration-scale", type=float, default=1.0)
    parser.add_argument("--no-playwright", action="store_true")
    args = parser.parse_args(argv)
    for name, choices in (("groups", base.GROUPS), ("tasks", TASKS)):
        selected = [s.strip() for s in getattr(args, name).split(",")]
        if len(selected) != len(set(selected)) or set(selected).difference(choices):
            parser.error(f"--{name} must select distinct values from {', '.join(choices)}")
        setattr(args, name, selected)
    if args.concurrency <= 0 or args.max_steps < 0 or args.duration_scale <= 0:
        parser.error("concurrency and duration-scale must be positive, max-steps nonnegative")
    if any(not math.isfinite(v) or v < 0 for v in (args.timeout, args.idle_timeout, args.duration_scale, args.start_timeout)):
        parser.error("timeouts and scale must be finite and nonnegative")
    return args


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    asyncio.run(run(parse_args()))
