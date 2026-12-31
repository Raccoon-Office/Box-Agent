"""Compare classic and orchestrated delivery on the same configured main model.

uv run python -m scripts.bench_complex --output /private/path/to/results
Run standalone on an isolated host. Real tools can run model-written code and
send requests to external services. Use a separate output directory per setup.
Results include full session logs and traces. Keep them private. Only configured and
override API keys are masked. Depth starts at zero for the root. Worker tokens
include specialists, as in bench_orchestrator.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from io import BytesIO
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch
from urllib.parse import unquote
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import yaml
from PIL import Image

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from box_agent import LLMClient, session_log
from box_agent.config import Config
from box_agent.events import DoneEvent, ErrorEvent, StepStart, StopReason, ToolCallResult, ToolCallStart
from box_agent.llm.worker_models import WorkerModels
from box_agent.orchestration_session import OrchestrationSession, orchestration_limits
from box_agent.retry import RetryConfig
from box_agent.runtime import run_agent_loop
from box_agent.schema import LLMProvider, Message
from box_agent.session_assembly import build_session_prompt
from box_agent.session_log import SessionLog
from box_agent.tools import mcp_loader
from box_agent.tools.browser_runtime_scope import reset_browser_session_key, set_browser_session_key
from box_agent.tools.delegations import DELEGATION_TOOL_NAMES
from box_agent.tools.jobs import BackgroundJobRegistry
from box_agent.tools.mcp_loader import cleanup_mcp_connections
from box_agent.tools.runtime import build_skill_runtime_context
from box_agent.tools.setup import add_workspace_tools, await_mcp_tools, initialize_base_tools, merge_mcp_tools
from box_agent.tools.skill_loader import SkillSelector, move_skill_slot_to_end
from box_agent.tools.skill_scratch import acleanup_skill_scratch_dir
from box_agent.tools.skill_tool import create_skill_tools
from scripts.bench_orchestrator import (
    BenchModels, BenchTrace, Case, add_model_args, model_overrides, open_clients, orchestrated, root_meter,
)
from scripts.probe_orchestrator import CURRENT, Meter, recording

CONFIG_DIR = Path("/Users/wangbo4/Library/Application Support/office-raccoon/agent/config")
ATTACHMENTS = Path("/Users/wangbo4/.t3/userdata/attachments")
EVAL35 = ATTACHMENTS / "ffe55d04-900e-4b6a-9a5d-73942f1bbafd-5b259e83-663d-4ac8-893d-0c9492276ddb-zip.zip"
INPUTS = ATTACHMENTS / "ffe55d04-900e-4b6a-9a5d-73942f1bbafd-76923265-9039-4613-af99-5c365d2b00ad-zip.zip"
GROUPS = ("classic_full", "orch_same_ack")
SERVERS = ("mcp-server-askecho-search-infinity", "box-agent-web-extract", "playwright")
REQUIRED = {"web_search", "web_extract", "generate_image", "inspect_images", "execute_code",
            "bash", "read_file", "write_file", "sub_agent", "get_skill", "list_skills"}
CROSS = "01_跨境支付行业全行业图谱与可行性分析报告.md"
STOCKS = ("stocks_weekly.xlsx", "stocks_weekly.png")


@dataclass(frozen=True)
class Task:
    category: str
    source: str
    question: str = ""


TASKS = {
    "E35_DS034": Task("search", "run-code-eval35/DS-034"),
    "E35_RCD09": Task("search", "run-code-eval35/RC-D09"),
    "E35_RCB2": Task("search", "run-code-eval35/RC-B2"),
    "E35_PPT_Luckin": Task("ppt", "run-code-eval35/prod_18bf8df6"),
    "E35_PPT_TikTok": Task("ppt", "run-code-eval35/prod_fb0f04fb"),
    "E35_PPT_CrossBorder": Task("ppt", "run-code-eval35/seq_1472"),
    "FS_T2I_Poster": Task("image", "飞书/T2I_1",
        "帮我做一张团建活动的海报，时间是下周日，地点是上海。我们计划白天去上海几个地标建筑（东方明珠、南京路、豫园），"
        "晚上游览外滩，中午和晚上都安排了上海特色的美食，你给我生成个海报，画面不要实景图，不过要体现出这次团建的完整安排。"),
    "FS_T2I_Comic": Task("image", "飞书/T2I_2",
        "帮我生成一个四格漫画，给幼儿园小朋友讲学校的卫生规定。1. 入园老师要检查指甲口鼻；2. 饭前便后要洗手；"
        "3. 餐后要清洁桌面；4. 玩完玩具要整理和洗手。"),
    "FS_Q57_Homepage": Task("frontend", "飞书/Q57",
        "请根据工作区中的参考图 input_images/6.png 复现个人主页 HTML，导航按钮（About Me/News/Publications）可点击。"),
    "FS_Q97_StocksHTML": Task("frontend", "飞书/Q97",
        "根据工作区中的数据 excel（stocks_weekly.xlsx）以及对应参考图（stocks_weekly.png），把苹果、特斯拉、英伟达、微软四家公司的周度股价"
        "画在一张交互式 HTML 折线图上，鼠标移到某条线时只高亮该公司曲线并显示其名称和数值。"),
    "FS_Q67_CO2Chart": Task("code_data", "飞书/Q67",
        "根据工作区中的 co2_per_capita.csv，找出 2023 年人均 CO2 排放前 3 的实体，绘制 1990-2023 趋势折线图并保存为 PNG 图片，"
        "同时在回答中列出前三名实体及其 2023 年数值。"),
    "FS_Q84_QRCode": Task("frontend", "飞书/Q84",
        "找一个可以免费开源的二维码生成库，做一个单文件 HTML 页面。页面支持两种模式：1. 输入姓名、职位、电话、邮箱、网站，"
        "生成 vCard 二维码；2. 直接输入任意文本或 URL 生成二维码，输出可下载 PNG。"),
}


def prepare(folder, task_id, eval35_zip=EVAL35, inputs_zip=INPUTS):
    """Only read named members. Never extract archive-supplied paths."""
    task = TASKS[task_id]
    question, inputs = task.question, {}
    if task_id.startswith("E35_"):
        prefix = f"run-code-eval35/cases/{task.source.split('/')[-1]}/"
        with ZipFile(eval35_zip, metadata_encoding="utf-8") as archive:
            question = archive.read(prefix + "question.txt").decode("utf-8-sig").strip()
            if task_id == "E35_PPT_TikTok":
                question += "\n请以 PPT（.pptx）文件形式交付。"
            if task_id == "E35_PPT_CrossBorder":
                inputs[CROSS] = archive.read(prefix + "inputs/" + CROSS)
    elif task_id in {"FS_Q57_Homepage", "FS_Q97_StocksHTML", "FS_Q67_CO2Chart"}:
        # This macOS ZIP stores UTF-8 names without the UTF-8 flag.
        with ZipFile(inputs_zip, metadata_encoding="utf-8") as archive:
            if task_id == "FS_Q57_Homepage":
                inputs["input_images/6.png"] = archive.read("输入文件/6.png")
            elif task_id == "FS_Q67_CO2Chart":
                inputs["co2_per_capita.csv"] = archive.read("输入文件/co2_per_capita.csv")
            else:
                with ZipFile(BytesIO(archive.read("输入文件/stocks_weekly.zip"))) as stocks:
                    inputs = {name: stocks.read(name) for name in STOCKS}
    folder.mkdir(parents=True)
    for name, data in inputs.items():
        path = folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
    return question, inputs


def year_checks(reply):
    """Treat explicit exclusions separately, including lists and table rows."""
    # The endpoints of the question's date range are not answer choices.
    reply = re.sub(r"(?<!\d)2020\s*[-–—]\s*2023(?!\d)", "", reply)
    negative = (r"不符合|不满足|未达|不达|未满足|排除|不包括|不合格|未通过|否|[❌✗×]|"
                r"\b(?:no|false|not|neither|failed|exclude[ds]?|didn['’]t)\b")
    positive = r"符合|满足|达标|通过|仅有|只有|[✅✓]|\b(?:yes|met|qualif\w*|both|only|pass(?:ed)?)\b"
    split = (r"[。；;！!\n]|\.(?!\d)|[，,]\s*(?=但|而|but|while|whereas|不符合|未达|排除|not\b|neither\b|exclude[ds]?\b)"
             r"|\s+(?:but|while|whereas)\s+|(?<=符合)[，,]|(?<=达标)[，,]|(?<=满足)[，,]")
    accepted, mentioned, excluded = set(), set(), set()
    for clause in re.split(split, reply, flags=re.I):
        years = set(re.findall(r"(?<!\d)202[0-3](?!\d)", clause))
        if re.search(negative, clause, re.I):
            excluded.update(years)
        elif re.search(positive, clause, re.I) or (
            len(years) > 1 and not re.sub(r"202[0-3]|\band\b|[年和及\s*,，、&]", "", clause, flags=re.I)
        ):
            accepted.update(years)
        else:
            mentioned.update(years)
    # Explicit answers take priority over neutral rows of historical data.
    selected = accepted or (mentioned - excluded)
    return dict(has_2021="2021" in selected, has_2023="2023" in selected,
                excludes_2020="2020" not in selected, excludes_2022="2022" not in selected)


_CO2_TARGETS = {"Singapore": ("新加坡", 32.289295), "Qatar": ("卡塔尔", 27.601795), "Malta": ("马耳他", 26.824337)}
_CO2_NAMES = {label.lower(): name for name, (alias, _) in _CO2_TARGETS.items() for label in (name, alias)}
_CO2_ENTITY = re.compile("(" + "|".join(_CO2_NAMES) + ")", re.I)
_CO2_YEAR = re.compile(r"(?<![\d.])(?:19|20)\d{2}(?!\d|\.\d)")
_CO2_VALUE = re.compile(r"(?<![\w.+\-−])(?<!\d,)\d+\.\d+(?![a-zA-Z0-9_%％]|\.\d|,\d)", re.ASCII)


def _co2_table_cells(reply):
    """Use only the requested year, or the sole numeric column in a yearless table."""
    def cells(line):
        return [cell.strip() for cell in line.strip().strip("|").split("|")]

    lines = reply.splitlines()
    for i in range(1, len(lines)):
        if "|" not in lines[i] or not all(re.fullmatch(r":?-+:?", c) for c in cells(lines[i])):
            continue
        header = cells(lines[i - 1])
        rows = []
        for j in range(i + 1, len(lines)):
            if "|" not in lines[j]:
                break
            row = cells(lines[j])
            if len(row) == len(header):
                rows.append(row)
        years = [_CO2_YEAR.findall(cell) for cell in header]
        columns = [k for k, labels in enumerate(years) if labels == ["2023"]]
        if not any(years):
            columns = [k for k in range(len(header)) if any(_CO2_VALUE.search(row[k]) for row in rows)]
        for row in rows:
            names = {_CO2_NAMES[m.lower()] for cell in row for m in _CO2_ENTITY.findall(cell)}
            if len(names) == 1:
                yield names.pop(), row[columns[0]] if len(columns) == 1 else ""


def co2_checks(reply):
    candidates = {name: set() for name in _CO2_TARGETS}
    table = list(_co2_table_cells(reply))
    if table:
        for name, cell in table:
            candidates[name].update(_CO2_VALUE.findall(cell))
    else:
        for line in reply.splitlines():
            # Split at every label, including the second half of bilingual names.
            parts = _CO2_ENTITY.split(line)
            heading = _CO2_YEAR.findall(parts[0])
            for label, text in zip(parts[1::2], parts[2::2]):
                values = candidates[_CO2_NAMES[label.lower()]]
                years = _CO2_YEAR.findall(text)
                if not years:
                    if not heading or heading[-1] == "2023":
                        values.update(_CO2_VALUE.findall(text))
                    continue
                # Keep explicit year/value pairs together, including reversed chronology.
                chunks = _CO2_YEAR.split(text)
                for year, chunk in zip(years, chunks[1:]):
                    if year == "2023":
                        values.update(_CO2_VALUE.findall(chunk))
                if years == ["2023"] and re.fullmatch(r"[\s年）).,，。；;]*", chunks[1]):
                    values.update(_CO2_VALUE.findall(chunks[0]))
    return {
        "correct_" + name: {round(float(n), 2) for n in candidates[name]} == {round(value, 2)}
        for name, (_, value) in _CO2_TARGETS.items()
    }


def report(path):
    targets = []
    if path.suffix.lower() == ".docx":
        with ZipFile(path) as doc:
            body = ET.fromstring(doc.read("word/document.xml"))
            text = "\n".join("".join(p.itertext()) for p in body.findall(".//{*}p"))
            if "word/_rels/document.xml.rels" in doc.namelist():
                rels = ET.fromstring(doc.read("word/_rels/document.xml.rels"))
                linked = {v for link in body.findall(".//{*}hyperlink")
                          for k, v in link.attrib.items() if k.endswith("}id")}
                targets = [r.get("Target", "") for r in rels if r.get("Id") in linked]
    else:
        text = path.read_text(encoding="utf-8-sig")
    url = r"""https?://[^\s<>"'）)\]，。；]+"""
    links = set(re.findall(url, "\n".join([text, *targets]), re.I))
    body = re.sub(url, "", text, flags=re.I)
    return body, len(links)


def slides(path):
    from pptx import Presentation

    deck = Presentation(path)
    texts = []
    for slide in deck.slides:
        texts.extend(node.text or "" for node in slide.element.iter() if node.tag.endswith("}t"))
    with ZipFile(path) as archive:
        names = archive.namelist()
        images = sum(bool(re.fullmatch(r"ppt/media/[^/]+\.(png|jpe?g|gif|bmp|tiff?|webp|svg|emf|wmf)", n, re.I))
                     for n in names)
        charts = sum(bool(re.fullmatch(r"ppt/charts/chart\d+\.xml", n)) for n in names)
    return " ".join(texts), dict(slide_count=len(deck.slides), image_count=images, chart_count=charts,
                                 pptx_bytes=path.stat().st_size)


def html_checks(task_id, html):
    def has(pattern):
        return bool(re.search(pattern, html, re.I))

    if task_id == "FS_Q57_Homepage":
        return dict(has_nav=all(has(p) for p in (r"About\s+Me", "News", "Publications")),
                    clickable=has(r"""<a\b[^>]*\bhref\s*=\s*['"]?#|\bonclick\s*=|addEventListener\s*\("""))
    if task_id == "FS_Q97_StocksHTML":
        return dict(has_companies=all(has(p) for p in ("苹果|apple|aapl", "特斯拉|tesla|tsla",
                                                       "英伟达|nvidia|nvda", "微软|microsoft|msft")),
                    has_script=has(r"<script\b[^>]*>\s*[^<\s]"),
                    has_hover=has(r"mouse(?:move|enter|over)|pointer(?:move|enter|over)|hover|emphasis\s*['\"]?\s*:"))
    return dict(has_vcard=has(r"\bvcard\b"), has_text_mode=has(r"文本|\burl\b|textarea|\btext\b"),
                has_qr=has(r"qr[.\-_ ]?(?:code|ious|gen|matrix)|qrcodegen|kjua|new\s+qr\b"),
                has_download=has(r"toDataURL\s*\(|\bdownload\b|toBlob\s*\("))


def inspect_file(path, task_id):
    """Return measurements and pass conditions for one complete deliverable."""
    category = TASKS[task_id].category
    if category == "search":
        body, links = report(path)
        dell = task_id == "E35_RCD09"
        terms = (r"U2724D(?![A-Z0-9])", r"U2724DE(?![A-Z0-9])", r"U2725QE(?![A-Z0-9])") if dell else ("北京", "上海", "深圳")
        chars = len(body.strip())
        return dict(report_chars=chars, url_count=links), dict(
            enough_text=chars >= (800 if dell else 1200), enough_links=links >= (3 if dell else 6),
            covers_all=all(re.search(term, body, re.I) for term in terms))
    if category == "ppt":
        text, stats = slides(path)
        flags = dict(valid_pptx=stats["slide_count"] > 0)
        if task_id != "E35_PPT_Luckin":
            flags["enough_slides"] = stats["slide_count"] >= 5
        if task_id == "E35_PPT_TikTok":
            flags["covers_modes"] = all(re.search(term, text, re.I) for term in ("CBT", "FBT", r"TikTok\s*Shipping"))
        return stats, flags
    if category == "frontend":
        html = path.read_text(encoding="utf-8-sig")
        return dict(html_bytes=path.stat().st_size), html_checks(task_id, html)
    with Image.open(path) as image:
        size, fmt = list(image.size), image.format
        image.verify()
    with Image.open(path) as image:
        image.load()
    formats = {"PNG"} if category == "code_data" else {"PNG", "JPEG", "WEBP"}
    return dict(image_size=size, image_bytes=path.stat().st_size), dict(valid_image=fmt in formats and min(size) > 0)


def read_cross_border(call, inputs):
    args = call["args"]
    if call["name"] == "read_file":
        return Path(str(args.get("path"))).name == CROSS
    code = str(args.get("command") or args.get("code") or "")
    if call["name"] not in {"bash", "execute_code"}:
        return False
    # Shell/Python reads sometimes select the file by glob. Check observed
    # content in that case rather than crediting a directory listing.
    excerpt = inputs.get(CROSS, b"").decode("utf-8-sig").partition("\n")[0].strip()
    reads = r"\b(cat|head|tail|sed|awk|grep|rg|less|open|read_text|read_bytes|readFileSync)\b"
    return bool((CROSS in code and re.search(reads, code)) or (excerpt and excerpt in call.get("text", "")))


_INTERMEDIATE_DIRS = {
    ".box-agent", ".build", "_qa", ".work", "verification", "qa", "tooling", "node_modules", "__pycache__",
}
_INTERMEDIATE_PREFIXES = tuple(prefix + sep for prefix in _INTERMEDIATE_DIRS for sep in ("-", "_"))


def intermediate(name):
    path = Path(name.lower())
    dirs = path.parts[:-1]
    for part in dirs:
        if part in _INTERMEDIATE_DIRS or part.startswith(_INTERMEDIATE_PREFIXES):
            return True
    # Render directories can also contain final exports. Scope test names to them.
    return "render" in dirs and bool(re.match(r"^(qa|probe|test)(?:[_-]|$)", path.stem))


def delivery_candidates(folder, files, extensions, successful, reply, checks):
    candidates, ignored = {}, []
    for name, path in files.items():
        if path.suffix.lower() in extensions:
            if intermediate(name):
                ignored.append(name)
            else:
                candidates[name] = path
    checks["ignored_intermediate_artifacts"] = ignored
    published = set()
    for call in successful:
        args = call["args"]
        if call["name"] != "publish_artifact" or args.get("action", "publish") not in {"publish", "commit"}:
            continue
        # Transaction commits only carry a write_id. The receipt names the final file.
        target = (call.get("raw_output") or {}).get("abs_path") or args.get("path")
        if target:
            path = Path(os.path.normpath(folder / target))
            if path.is_relative_to(folder):
                published.add(path.relative_to(folder).as_posix())
    selected = {name: path for name, path in candidates.items() if name in published}
    if selected:
        return selected
    # Keep URL-encoded spaces inside the path, even for an unknown URL whose
    # last word happens to name a local file. NUL cannot occur in a filename.
    reply = unquote(reply.replace("%20", "\0"))
    decoded = reply.replace("\0", " ")
    # Match whole paths once so "final qr.html" cannot also select "qr.html".
    names = [name for name in (*candidates, *ignored) if name in decoded]
    if not names:
        return candidates

    def path_pattern(path):
        return re.escape(path).replace(r"\ ", r"[ \x00]")

    alternatives = "|".join(map(path_pattern, sorted(names, key=len, reverse=True)))
    # Chinese prose can touch either end of a path. Keep ASCII path boundaries
    # and require absolute file URLs to point inside this trial's workspace.
    prefix = rf"(?:file://)?(?:{path_pattern(str(folder))}/|\./)?"
    pattern = rf"(?a)(?<![\w./\x00-]){prefix}({alternatives})(?![\w/\x00-]|\.\w)"
    references = {name.replace("\0", " ") for name in re.findall(pattern, reply)}
    return {name: path for name, path in candidates.items() if name in references} or candidates


def grade(folder, task_id, inputs, reply, operations, pending_names=()):
    category = TASKS[task_id].category
    files = {p.relative_to(folder).as_posix(): p for p in sorted(folder.rglob("*"))
             if not p.is_symlink() and p.is_file() and p.relative_to(folder).as_posix() not in inputs}
    produced = [dict(path=name, size=p.stat().st_size) for name, p in files.items()]
    calls = [c for c in operations if c["executed"]]
    successful = [c for c in calls if c["success"]]
    checks = {"has_" + name: any(c["name"] == name for c in calls)
              for name in ("web_search", "web_extract", "generate_image", "inspect_images", "get_skill")}
    checks["has_managed_browser"] = (
        any(c["name"].startswith("managed_browser_") for c in calls)
        or any(name.startswith("managed_browser_") for name in pending_names)
    )
    checks["skills_loaded"] = sorted({str(c["args"]["skill_name"]) for c in successful
                                      if c["name"] == "get_skill" and c["args"].get("skill_name")})
    required = {}
    if task_id == "E35_DS034":
        required.update(year_checks(reply))
    else:
        extensions = {"search": {".md", ".docx"}, "ppt": {".pptx"}, "image": {".png", ".jpg", ".jpeg", ".webp"},
                      "frontend": {".html"}, "code_data": {".png"}}[category]
        best = None
        candidates = delivery_candidates(folder, files, extensions, successful, reply, checks)
        for name, path in candidates.items():
            try:
                stats, flags = inspect_file(path, task_id)
            except Exception:
                # Corrupt files are failed candidates, not a reason to discard other outputs.
                continue
            rank = (all(flags.values()), sum(flags.values()), stats.get("slide_count", 0), path.stat().st_size)
            if best is None or rank > best[0]:
                best = rank, name, stats, flags
        required["valid_artifact"] = best is not None
        if best:
            checks.update(best[2], artifact=best[1])
            required.update(best[3])
        if category == "search":
            required["has_web_search"] = checks["has_web_search"]
        if task_id == "E35_PPT_CrossBorder":
            required["read_input"] = any(read_cross_border(c, inputs) for c in successful)
        if task_id == "FS_Q97_StocksHTML":
            required["inputs_intact"] = all(
                name in inputs and not (folder / name).is_symlink()
                and (folder / name).is_file() and (folder / name).read_bytes() == inputs[name]
                for name in STOCKS
            )
        if task_id == "FS_Q67_CO2Chart":
            required.update(co2_checks(reply))
    checks.update(required)
    failures = [key for key, passed in required.items() if not passed]
    return dict(ok=not failures, checks=checks, failure_reason=", ".join(failures) or None, produced_files=produced)


class ComplexTrace(BenchTrace):
    """Keep the existing call/usage accounting and also count orchestration tools."""

    def __init__(self, case):
        super().__init__(case)
        self.last_activity = monotonic()
        self.steps = {}
        self.child_step = ContextVar("classic_child_step", default=None)
        self.started = {}
        self.diagnostics = []

    def add(self, kind, **fields):
        self.last_activity = monotonic()
        super().add(kind, **fields)
        if kind == "model_output":
            event = self.events[-1]
            event.update(call=fields["call"], elapsed_s=fields["elapsed"])
            if event["role"] == "classic":
                event["role"] = event["client_role"]
                if event["role"] == "worker" and self.child_step.get():
                    event["worker"], event["step"] = self.child_step.get()
                else:
                    event["step"] = self.steps.get(event["role"])
            if event["role"] == "orchestrator":
                event["role"] = "root"

    def observe(self, event, child=""):
        self.last_activity = monotonic()
        scope = CURRENT.get()
        owner = scope.owner if scope else child or "root"
        if isinstance(event, StepStart):
            self.steps[owner] = event.step
        elif isinstance(event, ErrorEvent):
            self.diagnostics.append(dict(owner=owner, step=self.steps.get(owner), error=event.message))
        elif isinstance(event, ToolCallStart):
            dispatch = scope.row.dispatch_id if scope and scope.row else None
            self.started[owner, event.tool_call_id] = event.tool_name, self.last_activity, dispatch
        elif isinstance(event, ToolCallResult):
            key = owner, event.tool_call_id
            _, started, dispatch = self.started.pop(key, (None, None, None))
            args = self.pending.get(key, {})
            super().observe(event, child)
            if event.tool_name in DELEGATION_TOOL_NAMES:
                self.operations.append(dict(owner=owner, name=event.tool_name, args=args, executed=event.executed,
                                            success=event.success, text=event.content, job=None))
            self.operations[-1].update(
                step=self.steps.get(owner), tool_call_id=event.tool_call_id, error=event.error,
                dispatch_id=dispatch or (scope.row.dispatch_id if scope and scope.row else None),
                elapsed_s=monotonic() - started if started is not None else None,
                is_background=bool((event.raw_output or {}).get("job_id") or args.get("run_in_background")),
                raw_output=event.raw_output,
            )
            return
        super().observe(event, child)

    def details(self, session, secrets):
        tool_events = []
        for operation in self.operations:
            item = {k: v for k, v in operation.items() if k not in {"job", "name", "text"}}
            job = operation["job"]
            if job:
                result = job.final_result
                item["error"] = (result.error if result else None) or job.output_error or item["error"]
                if job.finished_at is not None:
                    item["elapsed_s"] = max(0, job.finished_at - job.started_at)
            content = operation["text"] or ""
            item.update(tool_name=operation["name"], content_preview=content)
            # The shell event carries stderr in its formatted content, separate from error.
            if not item["success"] or "[stderr]:" in content:
                item["content"] = content
            tool_events.append(item)
        for (owner, call_id), args in self.pending.items():
            name, started, dispatch = self.started[owner, call_id]
            tool_events.append(dict(owner=owner, step=self.steps.get(owner), tool_call_id=call_id,
                                    tool_name=name, dispatch_id=dispatch, args=args, executed=None, success=None,
                                    error="No result received", content_preview="", elapsed_s=monotonic() - started,
                                    is_background=None))
        llm_calls = []
        for event in sorted(self.events, key=lambda e: e["call"]):
            usage = event["usage"] or {}
            llm_calls.append(dict(call=event["call"], role=event["role"], owner=event["worker"] or event["role"],
                                  step=event["step"], dispatch_id=event["dispatch"], error=event["error"],
                                  model=event["model"], prompt_tokens=usage.get("prompt_tokens"),
                                  completion_tokens=usage.get("completion_tokens"), total_tokens=usage.get("total_tokens"),
                                  elapsed_s=event["elapsed_s"]))
        records = session.store.records.values() if session else ()
        dispatches = [dict(**r.short(), parent_id=r.parent_id, activity=r.activity, execution=r.execution,
                           artifacts=r.artifacts, text=r.text) for r in records]
        # Mask before slicing so a key crossing the preview boundary cannot leak a prefix.
        details = clean(dict(tool_events=tool_events, llm_calls=llm_calls, dispatches=dispatches,
                             errors=self.errors, diagnostics=self.diagnostics, answers=self.answers), secrets)
        for tool in details["tool_events"]:
            tool["content_preview"] = tool["content_preview"][:2000]
        for dispatch in details["dispatches"]:
            dispatch["text"] = dispatch["text"][:2000]
        return details

    def counters(self, session):
        metrics = self.metrics()
        for key in ("followup_ttfa_s", "side_task_s"):
            metrics.pop(key)
        breakdown = {}
        for call in self.operations:
            counts = breakdown.setdefault(call["name"], dict(success=0, failure=0))
            counts["success" if call["success"] else "failure"] += 1
        records = list(session.store.records.values()) if session else []
        depth = 2 if any(r.parent_id for r in records) else int(bool(records or metrics["worker_calls"]))
        return dict(**metrics, tools_breakdown=breakdown, dispatches_count=len(records), max_depth_used=depth)


def make_client(cfg):
    return LLMClient(
        api_key=cfg.api_key, provider=LLMProvider(cfg.provider), api_base=cfg.api_base,
        model=cfg.model, auth_file=cfg.auth_file, timeout=cfg.timeout, context_window=cfg.context_window,
        max_output_tokens=cfg.max_output_tokens or 8192, image_input=cfg.image_input,
        retry_config=RetryConfig(enabled=True, max_retries=2),
    )


def redact_session_logs(stack, secrets):
    encode = session_log._encode_record
    masked = [json.dumps(key, ensure_ascii=False)[1:-1].encode()
              for key in sorted(set(filter(None, secrets)), key=len, reverse=True)]

    def encode_redacted(record):
        encoded = encode(record)
        for key in masked:
            encoded = encoded.replace(key, b"[REDACTED]")
        return encoded

    stack.enter_context(patch.object(session_log, "_encode_record", encode_redacted))


async def setup_batch(args, stack, *, secrets=None):
    # MCP connections and server registrations are process-wide. Load once, before
    # starting concurrent trials. The explicit host path bypasses managed bootstrap.
    overrides = model_overrides(args)
    tmp = Path(stack.enter_context(TemporaryDirectory()))
    mcp = tmp / "mcp.json"
    servers = json.loads((args.config_dir / "mcp.system.json").read_text(encoding="utf-8"))["mcpServers"]
    selected = {k: json.loads(json.dumps(servers[k])) for k in SERVERS if k in servers}
    if "playwright" in selected and isinstance(selected["playwright"].get("env"), dict):
        env = selected["playwright"]["env"]
        key_file = env.get("RACCOON_BROWSER_VIEW_KEY_FILE")
        if key_file and not Path(key_file).is_file():
            for stale in ("RACCOON_BROWSER_VIEW_KEY_FILE", "RACCOON_BROWSER_HOST_FILE", "RACCOON_BROWSER_CLIENT_PID"):
                env.pop(stale, None)
    stack.enter_context(patch.dict(os.environ, {
        "BOX_AGENT_MCP_CONFIG_PATH": str(mcp), "BOX_AGENT_USER_MCP_CONFIG_PATH": "",
        "BOX_AGENT_SYSTEM_MCP_CONFIG_PATH": "", "BOX_AGENT_CONNECTOR_MCP_CONFIG_PATH": "",
        "BOX_AGENT_STANDARD_PLUGIN_ROOT": "", "BOX_AGENT_RESERVED_MCP_SERVER_NAMES": "",
    }))
    os.environ.pop("BOX_AGENT_HOME", None)
    config = Config.from_yaml(args.config_dir / "config.yaml")
    config.tools.enable_skills = False  # install the package-only loader per workspace below
    config.tools.enable_mcp = True
    config.tools.mcp_config_path = str(mcp)
    config.tools.mcp.playwright_per_session_context = True
    config.plugins["cua"] = {"runtime": {"enabled": False}}
    config.agent.max_steps = None if args.max_steps == 0 else args.max_steps
    cfg = config.llm.model_copy(update=overrides)
    # Keep the original key masked even after replacing config.llm.
    keys = {config.llm.api_key, cfg.api_key, config.image_generation.api_key}
    if overrides:
        config.llm = cfg
        if "box-agent-web-extract" in selected:
            home = tmp / "web-extract-home"
            home.mkdir(mode=0o700)
            (home / "config").mkdir(mode=0o700)
            data = yaml.safe_load((args.config_dir / "config.yaml").read_text(encoding="utf-8"))
            data.update(api_base=cfg.api_base, model=cfg.model, api_key=cfg.api_key, provider=cfg.provider)
            data.pop("auth_file", None)
            path = home / "config" / "config.yaml"
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
                yaml.safe_dump(data, out, allow_unicode=True)
            server = selected["box-agent-web-extract"]
            server["env"] = {**(server.get("env") or {}), "BOX_AGENT_HOME": str(home)}
    mcp.write_text(json.dumps({"mcpServers": selected}), encoding="utf-8")
    client, root_client = open_clients(args, stack, cfg, make_client)
    if root_client is not None:
        keys.add(root_client.api_key)
    if secrets is not None:
        secrets.extend(sorted(filter(None, keys), key=len, reverse=True))
    if overrides or root_client is not None:
        redact_session_logs(stack, keys)
    stack.push_async_callback(cleanup_mcp_connections)
    tools, _, mcp_task, _ = await initialize_base_tools(config, output=lambda *_: None, llm=client)
    merge_mcp_tools(tools, await await_mcp_tools(mcp_task))
    if not {"web_search", "web_extract"} <= {tool.name for tool in tools}:
        raise RuntimeError("Missing web_search or web_extract in the filtered MCP configuration")
    if "playwright" in selected:
        # Shared-context tools have the same names but cannot be delegated to workers.
        isolated = {tool.name for tool in tools if getattr(tool, "supports_isolated_browser_context", False)}
        missing = {"managed_browser_navigate", "managed_browser_take_screenshot"} - isolated
        if missing:
            raise RuntimeError("Missing isolated Playwright tools: " + ", ".join(sorted(missing)))
    return config, client, tools, root_client


async def catalog(folder, config, base_tools, child, log, stack, question):
    skills, loader = create_skill_tools(sources=[(Config.get_package_dir() / "skills", "builtin")],
                                        defer_discovery=True)
    if not await asyncio.to_thread(loader.discover_skills):
        raise RuntimeError("No bundled skills")
    tools = [*base_tools, *skills]
    runtime = build_skill_runtime_context(
        sandbox_mode=True, env_context={"runtimes": {"python": {"ready": True, "path": sys.executable}}},
    )
    registry = BackgroundJobRegistry(owner_id=uuid4().hex)
    scratch = add_workspace_tools(
        tools, config, folder, sandbox_mode=True, non_interactive=True, allow_full_access=False,
        output=lambda *_: None, llm=child, skill_runtime_context=runtime, job_registry=registry,
        process_owner_id=registry.default_owner_id, session_dir=log.path.parent, session_id=log.header["id"],
        auto_resolve_decisions=True, skill_entry="cli", skill_loader=loader,
    )
    tools = {tool.name: tool for tool in tools}
    stack.push_async_callback(acleanup_skill_scratch_dir, scratch)
    stack.push_async_callback(registry.aclose)
    if missing := REQUIRED.difference(tools):
        raise RuntimeError("Missing required tools: " + ", ".join(sorted(missing)))
    stack.push_async_callback(tools["execute_code"].shutdown_owned_sessions)
    stack.push_async_callback(tools["sub_agent"].shutdown_owned_resources)
    template = (Config.get_bundled_config_dir() / "system_prompt.md").read_text(encoding="utf-8")
    segments = []
    prompt = build_session_prompt(config, template, session_mode=None, workspace=folder, skills_slot=True,
                                  shell_name=tools["bash"].shell_name, child_prompt_segments=segments,
                                  skill_runtime_context=runtime, available_tools=frozenset(tools))
    selector = SkillSelector(loader)
    selector.bind(move_skill_slot_to_end(prompt))
    prompt = selector.update(question, refresh=False) or prompt
    tools["sub_agent"].set_parent_system_prompt("\n\n".join(segments))
    tools["sub_agent"].set_parent_session_log(log)
    return tools, prompt, runtime


async def classic(question, folder, trace, tools, prompt, main, log, config):
    trace.registry = tools["bash"].job_registry
    # Capture StepStart in the child task before its event is queued for the
    # parent. Parallel children share a Meter but inherit separate contexts.
    sub_agent = tools["sub_agent"]
    forward = sub_agent._put_sub_event

    def forward_child(queue, *, event, sub_agent_id, **kwargs):
        if isinstance(event, StepStart):
            trace.child_step.set((sub_agent_id, event.step))
        forward(queue, event=event, sub_agent_id=sub_agent_id, **kwargs)

    messages = [Message(role="system", content=prompt), Message(role="user", content=question)]
    events = run_agent_loop(
        llm=main, messages=messages, tools=tools, workspace_dir=str(folder),
        max_parallel_tools=config.agent.max_parallel_tools,
        max_delegated_tool_calls=config.tool_limits.general.max_delegated_tool_calls,
        parallel_tool_timeout_seconds=config.agent.parallel_tool_timeout_seconds,
        max_steps=config.agent.max_steps, tool_limits=config.tool_limits, token_limit=config.llm.context_token_limit,
        session_log=log, session_id=log.header["id"], session_turn=1, turn_id=uuid4().hex,
    )
    async with AsyncExitStack() as stack:
        stack.enter_context(patch.object(sub_agent, "_put_sub_event", forward_child))
        await stack.enter_async_context(aclosing(events))
        async for event in events:
            trace.observe(event)
            if isinstance(event, DoneEvent):
                trace.reply("main", event.final_content, event.stop_reason == StopReason.END_TURN)
                if event.stop_reason != StopReason.END_TURN:
                    trace.errors.append(event.stop_reason.value)


def clean(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
    elif isinstance(value, list):
        return [clean(item, secrets) for item in value]
    elif isinstance(value, dict):
        return {clean(name, secrets): clean(item, secrets) for name, item in value.items()}
    return value


def clean_logs(history, secrets):
    # Wait until all writers close. Keep the original JSONL records and any
    # persisted tool output byte-for-byte except for echoed credentials.
    if not secrets or history.is_symlink():
        return
    for path in history.rglob("*"):
        if path.is_symlink() or not path.is_file() or path.suffix not in {".jsonl", ".json", ".txt", ".log"}:
            continue
        keys = [json.dumps(key, ensure_ascii=False)[1:-1].encode() if path.suffix == ".jsonl" else key.encode()
                for key in secrets]
        with path.open("rb") as stream:
            if not any(any(key in line for key in keys) for line in stream):
                continue
            stream.seek(0)
            temporary = path.with_name(path.name + "." + uuid4().hex)
            with temporary.open("xb") as out:
                for line in stream:
                    for key in keys:
                        line = line.replace(key, b"[REDACTED]")
                    out.write(line)
        temporary.replace(path)


async def close_trial_browser(browser_key, trace):
    try:
        pool = mcp_loader.get_playwright_session_pool()
        detach = getattr(pool, "detach", None)
        if detach is None:
            await mcp_loader.close_browser_session(browser_key)
        else:
            cleanup = detach(browser_key)
            if cleanup is not None:
                await cleanup()
    except Exception as exc:
        error = f"Browser cleanup failed: {type(exc).__name__}: {exc}"
        trace.errors.append(error)
        trace.diagnostics.append(dict(owner="root", step=trace.steps.get("root"), error=error))


class IdleTimeoutError(TimeoutError):
    pass


@asynccontextmanager
async def idle_watchdog(trace, seconds):
    if not seconds:
        yield
        return

    # Let asyncio distinguish our cancellation from a caller cancelling the trial.
    deadline = asyncio.timeout(None)

    async def monitor():
        interval = min(1.0, max(0.01, seconds / 4))
        while True:
            await asyncio.sleep(interval)
            if monotonic() - trace.last_activity >= seconds:
                deadline.reschedule(asyncio.get_running_loop().time())
                return

    trace.last_activity = monotonic()
    try:
        async with deadline:
            watcher = asyncio.create_task(monitor())
            try:
                yield
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
    except TimeoutError as exc:
        if deadline.expired():
            raise IdleTimeoutError from exc
        raise


async def trial(args, group, task_id, folder, config, client, base_tools, secrets, root_client=None):
    history = folder.parent / "session_logs"
    trace_file = folder.parent / "trace.json"
    stale = [path for path in (folder, history, trace_file) if path.exists()]
    if stale:
        # A previous process stopped before writing its result. Keep all of
        # its evidence together and out of the new workspace and session log.
        interrupted = folder.with_name("interrupted-" + uuid4().hex)
        interrupted.mkdir()
        for path in stale:
            path.rename(interrupted / path.name)
        await asyncio.to_thread(clean_logs, interrupted / history.name, secrets)
    question, inputs = prepare(folder, task_id, args.eval35_zip, args.inputs_zip)
    case = Case(question, {})
    trace = ComplexTrace(case)
    # In orchestration mode CURRENT identifies worker/specialist calls even
    # with a single primary client. Classic sub_agent needs a separate meter.
    main, child = root_meter(group, client, root_client, trace), Meter(client, trace, "worker")
    session = None
    try:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(asyncio.to_thread, clean_logs, history, secrets)
            browser_key = f"bench:{group}:{task_id}:{uuid4().hex}"
            stack.push_async_callback(close_trial_browser, browser_key, trace)
            stack.callback(reset_browser_session_key, set_browser_session_key(browser_key))
            log = SessionLog.create(history, session_id=uuid4().hex, cwd=folder)
            stack.callback(log.close)
            tools, prompt, runtime = await catalog(folder, config, base_tools, child, log, stack, question)
            started = monotonic()
            try:
                async with (
                    asyncio.timeout(args.timeout if args.timeout > 0 else None),
                    idle_watchdog(trace, args.idle_timeout),
                ):
                    if group == "classic_full":
                        await classic(question, folder, trace, tools, prompt, main, log, config)
                    else:
                        budget, batch_timeout = orchestration_limits(config)
                        session = OrchestrationSession(
                            models=BenchModels(main, child) if root_client is not None else WorkerModels(main),
                            catalog=tools, workspace=folder, log=log,
                            interactive=False, capacity=config.agent.max_parallel_tools, auto_ack_dispatches=True,
                            max_steps=config.agent.max_steps, config=config, skill_runtime_context=runtime,
                            budget=budget, batch_timeout=batch_timeout,
                            tool_limits=config.tool_limits, token_limit=config.llm.context_token_limit,
                        )
                        await orchestrated(case, folder, 1, trace, session)
            except Exception as exc:
                trace.errors.append(f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)
            elapsed = monotonic() - started
    except BaseException as exc:
        trace.errors.append(f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)
        raise
    finally:
        trace.settle()
        await asyncio.to_thread(save, trace_file, trace.details(session, secrets))
    reply = trace.answers.get("main", [""])[-1] or ""
    pending_names = [name for name, _, _ in trace.started.values()]
    score = await asyncio.to_thread(grade, folder, task_id, inputs, reply, trace.operations, pending_names)
    error = ", ".join(trace.errors) or None
    if error:
        score.update(ok=False, failure_reason=", ".join(filter(None, (error, score["failure_reason"]))))
    task = TASKS[task_id]
    row = dict(group=group, task_id=task_id, category=task.category, source=task.source,
               total_s=elapsed, **trace.counters(session), **score, final_reply=reply, error=error,
               trace_file=trace_file.name, session_logs_dir=history.name)
    row = clean(row, secrets)
    row["final_reply"] = row["final_reply"][:4000]
    return row


def save(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


async def run(args):
    model_overrides(args, root=True)
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    slots = asyncio.Semaphore(args.concurrency)
    pending, rows = [], {}
    keys = [(group, task) for task in args.tasks for group in args.groups]
    for key in keys:
        path = output / "-".join(key) / "result.json"
        if path.is_file() and path.stat().st_size:
            rows[key] = json.loads(path.read_text(encoding="utf-8"))
        else:
            pending.append((key, path))

    async def once(key, path):
        async with slots:
            row = await trial(args, *key, path.parent / "workspace", config, client, tools, secrets, root_client)
            save(path, row)
            rows[key] = row
            print(*key, row["ok"], row["failure_reason"], round(row["total_s"], 2), row["total_tokens"], flush=True)

    if pending:
        async with AsyncExitStack() as stack:
            secrets = []
            config, client, tools, root_client = await setup_batch(args, stack, secrets=secrets)
            with recording():
                async with asyncio.TaskGroup() as batch:
                    for key, path in pending:
                        batch.create_task(once(key, path))
    save(output / "summary.json", [rows[key] for key in keys])


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_model_args(parser)
    parser.add_argument("--config-dir", type=Path, default=CONFIG_DIR)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--eval35-zip", type=Path, default=EVAL35)
    parser.add_argument("--inputs-zip", type=Path, default=INPUTS)
    parser.add_argument("--groups", default=",".join(GROUPS))
    parser.add_argument("--tasks", default=",".join(TASKS))
    parser.add_argument("--concurrency", type=int, default=3)
    # Only a benchmark watchdog for hung trials, independent of product timeouts.
    parser.add_argument("--timeout", type=float, default=0, help="Total seconds per trial (0 for unlimited).")
    parser.add_argument("--idle-timeout", type=float, default=600,
                        help="Seconds without trace activity before cancellation (0 to disable).")
    parser.add_argument("--max-steps", type=int, default=0, help="Step limit per run (0 for unlimited).")
    args = parser.parse_args(argv)
    for name, choices in (("groups", GROUPS), ("tasks", TASKS)):
        selected = [s.strip() for s in getattr(args, name).split(",")]
        if len(selected) != len(set(selected)) or set(selected).difference(choices):
            parser.error(f"--{name} must select distinct values from {', '.join(choices)}")
        setattr(args, name, selected)
    if args.concurrency <= 0:
        parser.error("concurrency must be positive")
    for name in ("timeout", "idle_timeout"):
        value = getattr(args, name)
        if not math.isfinite(value) or value < 0:
            parser.error(f"--{name.replace('_', '-')} must be finite and nonnegative")
    if args.max_steps < 0:
        parser.error("max-steps must be nonnegative")
    return args


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    asyncio.run(run(parse_args()))
