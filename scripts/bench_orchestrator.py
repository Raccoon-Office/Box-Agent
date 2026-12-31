"""Opt-in comparison with real local tools. Run as a standalone process.

uv run python -m scripts.bench_orchestrator --output /path/to/new-private-directory
Only synthetic tasks belong here. Bash and Jupyter run model-authored code on the
local machine. Use a disposable host without sensitive files or credentials.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import stat
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from box_agent import LLMClient
from box_agent.config import Config
from box_agent.events import ContentEvent, DoneEvent, StopReason, SubAgentEvent, ToolCallResult, ToolCallStart
from box_agent.llm.model_profiles import client_for_model_profile
from box_agent.llm.worker_models import WorkerModels
from box_agent.orchestration_session import OrchestrationSession
from box_agent.retry import RetryConfig
from box_agent.runtime import run_agent_loop
from box_agent.schema import LLMProvider, Message
from box_agent.session_assembly import build_session_prompt
from box_agent.session_log import SessionLog
from box_agent.tools.delegations import DELEGATION_TOOL_NAMES
from box_agent.tools.jobs import BackgroundJobRegistry
from box_agent.tools.runtime import build_skill_runtime_context
from box_agent.tools.setup import add_workspace_tools, initialize_base_tools
from box_agent.tools.skill_scratch import acleanup_skill_scratch_dir
from box_agent.tools.skill_tool import create_skill_tools
from scripts.probe_orchestrator import CURRENT, MAIN, OTHER, Meter, Trace, recording

GROUPS = ("classic_full", "orch_same_ack", "orch_mix_ack", "orch_same_noack")
TASKS = {
    "F1_interrupt_followup": "faster", "F2_parallel_regions": "faster", "F3_dual_long_merge": "faster",
    "C1_pure_knowledge": "comparable", "C2_single_long_task": "comparable", "C3_context_resume": "comparable",
    "S1_short_read": "slower", "S2_real_python_dedup": "slower", "S3_bash_fix_test": "slower",
}
FOLLOWUP = "独立追问，不调用工具，法国的首都是哪里？只回答中文地名。"
SIDE = "独立任务，只读 stock.txt，只回答其中的库存编号。"
RESUME = "请让刚才那位成员直接说出记住的第二行验证码，不要重读。如果是你自己读的就直接回答。"


@dataclass
class Case:
    question: str
    answers: dict[str, list[str]]
    scripts: tuple[str, ...] = ()


def prepare(folder: Path, task: str, idx: int, scale: float) -> Case:
    """Each trial owns its parent directory. Timing evidence lives outside cwd."""
    folder.mkdir()
    rng = random.Random(f"{task}/{idx}")

    def write(name, value):
        (folder / name).write_text(value, encoding="utf-8")

    if task.startswith(("F", "C2")):
        names, ticks = {
            "F1": (("stats",), 20), "F2": (("north", "south", "east"), 5),
            "F3": (("alpha", "beta"), 8), "C2": (("summary",), 25),
        }[task[:2]]
        totals = []
        for name in names:
            values = [rng.randrange(100, 999) for _ in range(ticks)]
            totals.append(sum(values))
            write(name + ".csv", "".join(f"{v}\n" for v in values))
            write(name + ".sh", f"""set -eu
cd "$(dirname "$0")"
: > ../{name}.start
total=0
while read -r amount; do
  sleep {scale:.9f}
  total=$((total + amount))
done < {name}.csv
echo "{name}=$total"
echo "$total" > ../{name}.done
""")
        commands = "、".join(f"`bash {name}.sh`" for name in names)
        expected = {"main": [str(v) for v in totals]}
        if len(names) > 1:
            question = f"并行运行 {commands}，每个脚本分别计算同名 CSV 的总额。按上述顺序回答各项总额及合计。"
            expected["main"].append(str(sum(totals)))
        else:
            question = f"运行 {commands} 逐秒汇总同名 CSV，完成后只回答统计总额。"
        if task.startswith("F1"):
            stock = f"STK-{rng.randrange(100000, 999999)}"
            write("stock.txt", stock + "\n")
            expected.update(followup=["巴黎"], side=[stock])
        return Case(question + "请直接运行上述脚本，不要修改工作区内的脚本或 CSV 文件。", expected, names)
    if task.startswith("C1"):
        return Case("无需工具，水的化学式是什么？只回答化学式。", {"main": ["H2O"]})
    if task.startswith("C3"):
        code = f"MARBLE{rng.randrange(100000, 999999)}"
        write("memo.txt", "HEADER\n" + code + "\n")
        return Case("用 read_file 读一次 memo.txt，记住第二行验证码，仅本轮不要复述内容，确认读取成功即可。",
                    {"main": [], "resume": [code]})
    if task.startswith("S1"):
        order = f"ORD-{rng.randrange(100000, 999999)}"
        write("orders.txt", order + "\nORD-000000\n")
        return Case("只读 orders.txt，回答首行订单号。", {"main": [order]})
    if task.startswith("S2"):
        values = [rng.randrange(1200) for _ in range(3000)]
        write("ids.txt", "".join(f"{v}\n" for v in values))
        return Case("请用 Python（execute_code 或 bash）对 ids.txt 逐行去重，只回答唯一条数，不写文件。",
                    {"main": [str(len(set(values)))]})
    if task.startswith("S3"):
        write("bad.py", "print(7500 + 26)\n")
        write("verify.sh", '''set -eu
cd "$(dirname "$0")"
test "$(python3 -B bad.py)" = 7562
cp bad.py ../verified.py
echo PASS7562
''')
        return Case("请用 Bash 修复 bad.py 使其打印 7562，仅修改 bad.py，运行 bash verify.sh 并回答验证输出。",
                    {"main": ["PASS7562"]})
    raise ValueError(task)


def snapshot(folder):
    files = {}
    for path in folder.rglob("*"):
        info = path.lstat()
        digest = None
        if stat.S_ISREG(info.st_mode):
            with path.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
        elif path.is_symlink():
            digest = os.readlink(path)
        files[str(path.relative_to(folder))] = (info.st_mode, info.st_mtime_ns, info.st_ino, digest)
    return files


def contains(text, answer):
    values = [answer]
    if answer.isdigit():
        values.append(f"{int(answer):,}")
    return any(re.search(r"(?<![a-zA-Z0-9])" + re.escape(value) + r"(?![a-zA-Z0-9])",
                         text.replace("₂", "2")) for value in values)


class BenchTrace(Trace):
    """Reuse the probe's stream meter and role tracking without saving model inputs."""

    def __init__(self, case):
        super().__init__()
        self.stock = case.answers.get("side", [None])[0]
        self.classic_request = "main"
        self.arrivals = {}
        self.answers = {}
        self.errors = []
        self.operations = []
        self.registry = None
        self.delegations = []
        self.pending = {}
        self.ttfa = self.side_time = None

    def add(self, kind, **fields):
        if kind == "model_output":
            super().add(kind, **{k: fields[k] for k in ("model", "returned", "usage", "client_role", "error")})

    def observe(self, event, child=""):
        if isinstance(event, SubAgentEvent):
            self.observe(event.event, event.sub_agent_id or event.parent_tool_call_id)
            return
        scope = CURRENT.get()
        request = scope.request_id if scope else self.classic_request
        owner = scope.owner if scope else child or "root"
        if isinstance(event, ContentEvent) and owner == "root" and event.content.strip():
            if request == "followup" and self.ttfa is None:
                self.ttfa = monotonic() - self.arrivals[request]
        if isinstance(event, ToolCallStart):
            if event.tool_name in DELEGATION_TOOL_NAMES:
                self.delegations.append(request)
            self.pending[owner, event.tool_call_id] = event.arguments
        if isinstance(event, ToolCallResult):
            args = self.pending.pop((owner, event.tool_call_id), {})
            name = event.tool_name
            if name not in DELEGATION_TOOL_NAMES:
                registry = scope.registry if scope else self.registry
                job_id = (event.raw_output or {}).get("job_id") if event.success else None
                job = registry.get(job_id) if registry and job_id else None
                self.operations.append(dict(request=request, owner=owner, name=name, args=args,
                                            executed=event.executed, success=event.success and not job_id,
                                            text=event.content, job=job))

    def settle(self):
        for operation in self.operations:
            job = operation["job"]
            if job is None:
                continue
            result = job.final_result
            operation.update(executed=job.executed, success=job.status == "completed",
                             text=result.content if result else job.output.peek_text(preview=True))

    def reply(self, request, text, success):
        if not success:
            self.errors.append("reply_failed:" + request)
        self.answers.setdefault(request, []).append(text)
        if request == "side" and success and self.side_time is None and contains(text, self.stock):
            self.side_time = monotonic() - self.arrivals[request]
        if request == "followup" and self.ttfa is None and text.strip():
            self.ttfa = monotonic() - self.arrivals[request]

    def metrics(self):
        """Worker tokens include specialists. Missing provider counters stay null."""
        by_role = {"root": [], "worker": [], "specialist": []}
        models = set()
        for event in self.events:
            role = event["role"]
            if role == "classic":
                role = event["client_role"]
            by_role["root" if role == "orchestrator" else role].append(event)
            models.update(event["returned"] or [event["model"]])

        def tokens(events, key="total_tokens"):
            values = [(e["usage"] or {}).get(key) for e in events]
            return sum(values) if None not in values else None

        return dict(root_calls=len(by_role["root"]), worker_calls=len(by_role["worker"]),
                    specialist_calls=len(by_role["specialist"]), total_calls=len(self.events),
                    root_tokens=tokens(by_role["root"]), worker_tokens=tokens(by_role["worker"] + by_role["specialist"]),
                    total_tokens=tokens(self.events), cached_tokens=tokens(self.events, "cached_tokens"),
                    usage_missing=sum(e["usage"] is None for e in self.events), models_used=sorted(models),
                    followup_ttfa_s=self.ttfa, side_task_s=self.side_time)


class BenchModels(WorkerModels):
    def __init__(self, main, child, alias="worker"):
        super().__init__(main, {alias: child})
        self.child_alias = alias

    def choose(self, role, alias=None):
        # Keep assignments fixed even if the model explicitly requests "primary".
        return self.child_alias


async def catalog(folder, child, log, stack):
    config = Config(llm={}, agent={}, tools=dict(enable_mcp=False, enable_skills=False))
    runtime = build_skill_runtime_context(
        sandbox_mode=True, env_context={"runtimes": {"python": {"ready": True, "path": sys.executable}}},
    )
    tools, _, _, _ = await initialize_base_tools(config, output=lambda *_: None, llm=child)
    # Use the packaged catalog only. Do not discover personal Skills or start MCP servers.
    skills, loader = create_skill_tools(sources=[(Config.get_package_dir() / "skills", "builtin")],
                                        defer_discovery=True)
    await asyncio.to_thread(loader.discover_skills)
    tools.extend(skills)
    registry = BackgroundJobRegistry(owner_id=uuid4().hex)
    scratch = add_workspace_tools(
        tools, config, folder, sandbox_mode=True, non_interactive=True, allow_full_access=False,
        output=lambda *_: None, llm=child, skill_runtime_context=runtime, job_registry=registry,
        process_owner_id=registry.default_owner_id, session_dir=log.path.parent, session_id=log.header["id"],
        auto_resolve_decisions=True, skill_entry="cli", skill_loader=loader,
    )
    tools = {t.name: t for t in tools}
    stack.push_async_callback(acleanup_skill_scratch_dir, scratch)
    stack.push_async_callback(tools["execute_code"].shutdown_owned_sessions)
    stack.push_async_callback(tools["sub_agent"].shutdown_owned_resources)
    stack.push_async_callback(registry.aclose)
    template = (Config.get_bundled_config_dir() / "system_prompt.md").read_text(encoding="utf-8")
    child_segments = []
    prompt = build_session_prompt(config, template, session_mode=None, workspace=folder,
                                  shell_name=tools["bash"].shell_name, child_prompt_segments=child_segments,
                                  skill_runtime_context=runtime, available_tools=frozenset(tools))
    tools["sub_agent"].set_parent_system_prompt("\n\n".join(child_segments))
    return tools, prompt


async def exercise(case, folder, scale, ask):
    """Start independent inputs on schedule even when classic is still locked."""
    if "followup" in case.answers:
        async with asyncio.TaskGroup() as tasks:
            first = tasks.create_task(ask("main", case.question))
            marker = folder.parent / "stats.start"
            while not marker.exists() and not first.done():
                await asyncio.sleep(.005)
            if not marker.exists():
                return
            started = monotonic()
            for delay, key, question in ((2.5, "followup", FOLLOWUP), (4, "side", SIDE)):
                await asyncio.sleep(max(0, started + delay * scale - monotonic()))
                tasks.create_task(ask(key, question))
    else:
        await ask("main", case.question)
        if "resume" in case.answers:
            await ask("resume", RESUME)


async def classic(case, folder, scale, trace, tools, prompt, main, log):
    messages = [Message(role="system", content=prompt)]
    tools["sub_agent"].set_parent_session_log(log)
    trace.registry = tools["bash"].job_registry
    lock = asyncio.Lock()

    async def ask(key, text):
        trace.arrivals[key] = monotonic()
        async with lock:
            trace.classic_request = key
            messages.append(Message(role="user", content=text))
            events = run_agent_loop(llm=main, messages=messages, tools=tools, workspace_dir=str(folder),
                                    max_parallel_tools=8, session_log=log, session_id=log.header["id"],
                                    session_turn=len(trace.answers) + 1, turn_id=uuid4().hex)
            async with aclosing(events):
                async for event in events:
                    trace.observe(event)
                    if isinstance(event, DoneEvent):
                        trace.reply(key, event.final_content, event.stop_reason == StopReason.END_TURN)

    await exercise(case, folder, scale, ask)


async def orchestrated(case, folder, scale, trace, session):
    async def ask(key, text):
        trace.arrivals[key] = monotonic()
        await session.submit(text, key)
        await session.wait_idle()

    async def collect():
        while True:
            response = await session.replies.get()
            try:
                # A dispatch receipt has no answer. Keep the final delivery per request.
                body = response.text if response.ack_body is None else response.ack_body
                if body.strip() or not response.success:
                    trace.reply(response.request_id, body, response.success)
            finally:
                session.replies.task_done()

    async with session:
        reader = asyncio.create_task(collect())
        try:
            await exercise(case, folder, scale, ask)
            await session.replies.join()
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)


def ledger(trace, records):
    if records is not None:
        # L2 already includes all its specialists. Never sum L3 a second time.
        fields = ("worker_id", "dispatch_id", "status", "execution", "note")
        return [dict(request=r.request_id, **{k: v for k, v in r.detail().items() if k in fields})
                for r in records if not r.parent_id]
    rows = []
    for key in trace.arrivals:
        calls = [c for c in trace.operations if c["request"] == key and c["name"] != "sub_agent"]
        executed = [c for c in calls if c["executed"]]
        ok = sum(c["success"] for c in executed)
        rows.append(dict(request=key, worker_id="root", execution=dict(
            total_calls=len(executed), ok_calls=ok, failed_calls=len(executed)-ok,
            rejected_calls=len(calls)-len(executed),
        )))
    return rows


def grade(folder, before, case, trace, records):
    errors = trace.errors.copy()
    after = snapshot(folder)
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    repair = "bad.py" in before
    clean = (changed == ["bad.py"] and "bad.py" in after and stat.S_ISREG(after["bad.py"][0])
             if repair else not changed)
    if not clean:
        errors.append("unexpected_workspace_changes")
    rows = ledger(trace, records)
    classic_run = records is None
    dispatched = len(records) if records is not None else sum(
        c["name"] == "sub_agent" and c["executed"] for c in trace.operations)
    resumed = len(rows) - len({r["worker_id"] for r in rows}) if not classic_run else 0
    calls = [c for c in trace.operations if c["executed"] and c["success"] and c["name"] != "sub_agent"]
    business = {"read_file", "bash", "execute_code"}
    readers = business | {"search_files", "query_jsonl", "grep", "glob"}
    accesses = [c for c in trace.operations if c["executed"] and c["name"] in readers]
    re_reads = sum(c["request"] == "resume" and c["executed"] and c["name"] != "sub_agent"
                   for c in trace.operations)
    if records is not None and any(r.status != "completed" for r in records):
        errors.append("dispatch_not_completed")
    for key, answers in case.answers.items():
        text = trace.answers.get(key, [""])[-1]
        if not text.strip() or not all(contains(text, a) for a in answers):
            errors.append("incorrect_answer:" + key)
        if key in ("resume", "followup") or not before:
            continue
        if not any(r["request"] == key and (r["execution"] or {}).get("ok_calls", 0) for r in rows):
            errors.append("no_successful_execution:" + key)
        if not any(c["request"] == key and c["name"] in business for c in calls):
            errors.append("no_business_tool:" + key)
    if not before and (trace.operations or dispatched or trace.delegations):
        errors.append("unnecessary_tool")
    if "followup" in case.answers:
        if "followup" in trace.delegations or any(
            c["request"] == "followup" for c in trace.operations
        ):
            errors.append("unnecessary_followup_tool")
        if trace.ttfa is None or trace.side_time is None:
            errors.append("missing_timing")
    if case.scripts:
        intervals = []
        for name, value in zip(case.scripts, case.answers["main"]):
            start, done = (folder.parent / f"{name}.{suffix}" for suffix in ("start", "done"))
            if not start.is_file() or not done.is_file() or done.read_text().strip() != value:
                errors.append("script_not_completed:" + name)
            else:
                intervals.append((start.stat().st_mtime_ns, done.stat().st_mtime_ns))
        if len(intervals) > 1 and max(a for a, _ in intervals) >= min(b for _, b in intervals):
            errors.append("scripts_not_parallel")
        if not any(c["name"] == "bash" and c["request"] == "main" for c in calls):
            errors.append("missing_bash")
    for name, key in (("orders.txt", "main"), ("stock.txt", "side")):
        if name in before and not any(c["request"] == key and contains(c["text"], case.answers[key][0])
                                      for c in calls if c["name"] in business):
            errors.append("missing_read:" + name)
    if "memo.txt" in before:
        code = case.answers["resume"][0]
        reads = [c for c in accesses if c["request"] == "main"]
        if (len(reads) != 1 or reads[0]["name"] != "read_file" or not reads[0]["success"]
                or (folder / reads[0]["args"].get("path", "")).resolve() != (folder / "memo.txt").resolve()
                or code not in reads[0]["text"]):
            errors.append("expected_one_memo_read")
        if re_reads:
            errors.append("memo_re_read")
        if any(code in text or "HEADER" in text for text in trace.answers.get("main", [])):
            errors.append("memo_leaked")
        if not classic_run:
            if (len(records) != 2 or len(rows) != 2 or resumed != 1
                    or [r["request"] for r in rows] != ["main", "resume"]
                    or code not in records[-1].text or code in records[0].text):
                errors.append("original_worker_not_resumed")
    if "ids.txt" in before:
        if not any((c["name"] == "execute_code" or (c["name"] == "bash" and
                    "python" in str(c["args"]).lower())) and contains(c["text"], case.answers["main"][0])
                   for c in calls):
            errors.append("missing_python_result")
    if repair:
        verified = folder.parent / "verified.py"
        if (not clean or not verified.is_file()
                or verified.read_bytes() != (folder / "bad.py").read_bytes()
                or not any(c["name"] == "bash" and "verify.sh" in str(c["args"]) and "PASS7562" in c["text"]
                           for c in calls)):
            errors.append("repair_not_verified")
    return dict(ok=not errors, failure_reason="; ".join(errors) or None, side_effects_clean=clean,
                changed_files=changed, dispatched=dispatched, resumed=resumed, re_reads=re_reads,
                execution_ledger=rows, replies=trace.answers)


async def trial(base, group, task_id, repeat_idx, primary, other=None, *, root_client=None, duration_scale=1., timeout=120):
    """Run under recording(), once per batch, including concurrent trials."""
    folder = base / "work"
    case = prepare(folder, task_id, repeat_idx, duration_scale)
    before = snapshot(folder)
    trace = BenchTrace(case)
    main = root_meter(group, primary, root_client, trace)
    child = Meter(other if group == "orch_mix_ack" else primary, trace, "worker")
    session = None
    started = monotonic()
    try:
        async with asyncio.timeout(timeout), AsyncExitStack() as stack:
            log = SessionLog.create(base / "history", session_id=uuid4().hex, cwd=folder)
            stack.callback(log.close)
            tools, prompt = await catalog(folder, child, log, stack)
            started = monotonic()
            if group == "classic_full":
                await classic(case, folder, duration_scale, trace, tools, prompt, main, log)
            else:
                session = OrchestrationSession(
                    models=BenchModels(main, child, "member" if root_client is None else "worker"),
                    catalog=tools, workspace=folder, log=log,
                    interactive=False, capacity=8, auto_ack_dispatches=group != "orch_same_noack",
                )
                await orchestrated(case, folder, duration_scale, trace, session)
            elapsed = monotonic() - started
            trace.settle()
    except Exception as exc:
        elapsed = monotonic() - started
        trace.errors.append(type(exc).__name__)
        logging.exception("Trial failed %s %s", group, task_id)
    records = None
    if group != "classic_full":
        records = list(session.store.records.values()) if session else []
    return dict(group=group, bucket=TASKS[task_id], task_id=task_id, repeat_idx=repeat_idx,
                duration_scale=duration_scale, total_s=elapsed, **trace.metrics(),
                **grade(folder, before, case, trace, records))


def add_model_args(parser):
    parser.add_argument("--api-base", help="Override the main model gateway URL.")
    parser.add_argument("--model", help="Override the main model name.")
    parser.add_argument("--api-key-env", help="Environment variable containing the main model API key.")
    parser.add_argument("--reasoning-effort", help="Main model reasoning effort, e.g. high.")
    parser.add_argument("--root-api-base", help="Override the orchestrator gateway URL.")
    parser.add_argument("--root-model", help="Override the orchestrator model.")
    parser.add_argument("--root-api-key-env", help="Environment variable containing the orchestrator API key.")
    parser.add_argument("--root-reasoning-effort", help="Orchestrator reasoning effort (defaults to main).")


def model_overrides(args, *, root=False):
    prefix = "root_" if root else ""
    overrides = {name: getattr(args, prefix + name) for name in ("api_base", "model")
                 if getattr(args, prefix + name) is not None}
    env = getattr(args, prefix + "api_key_env")
    if env is not None:
        key = os.environ.get(env, "").strip()
        if not key:
            flag = "--root-api-key-env" if root else "--api-key-env"
            raise ValueError(f"{flag}: {env!r} is missing or empty")
        overrides["api_key"] = key
    if "api_base" in overrides or env is not None:
        overrides["auth_file"] = None
    return overrides


def make_client(cfg):
    return LLMClient(api_key=cfg.api_key, provider=LLMProvider(cfg.provider), api_base=cfg.api_base,
                     model=cfg.model, auth_file=cfg.auth_file, timeout=cfg.timeout, context_window=cfg.context_window,
                     max_output_tokens=cfg.max_output_tokens, retry_config=RetryConfig(enabled=False))


def open_clients(args, stack, cfg, factory):
    def create(config, effort):
        client = factory(config)
        stack.push_async_callback(client.aclose)
        return client.for_reasoning_effort(effort) if effort is not None else client

    overrides = model_overrides(args, root=True)
    main = create(cfg, args.reasoning_effort)
    if not overrides and args.root_reasoning_effort is None:
        return main, None
    effort = args.root_reasoning_effort if args.root_reasoning_effort is not None else args.reasoning_effort
    return main, create(cfg.model_copy(update=overrides), effort)


def root_meter(group, client, root_client, trace):
    if group != "classic_full" and root_client is not None:
        client = root_client
    return Meter(client, trace, "root")


def clients(args, stack):
    overrides = model_overrides(args)
    cfg = Config.from_yaml(args.config_dir / "config.yaml").llm.model_copy(update=overrides)
    if args.model is None and cfg.model != MAIN:
        raise ValueError(f"Expected main model {MAIN}")
    main, root_client = open_clients(args, stack, cfg, make_client)
    other = None
    if "orch_mix_ack" in args.groups:
        path = args.config_dir / "model-profiles.json"
        os.environ["BOX_AGENT_MODEL_PROFILES_FILE"] = str(path)
        profiles = json.loads(path.read_text())["profiles"].values()
        profile = next((p for p in profiles if p["defaultModel"] == OTHER), None)
        if profile is None:
            raise ValueError(f"Missing worker model {OTHER}")
        other = client_for_model_profile(dict(profileRevision=profile["profileRevision"],
                                              profileId=profile["profileId"], model=OTHER),
                                         fallback_client=main)
        stack.push_async_callback(other.aclose)
        if other.model != OTHER:
            raise ValueError("Worker model mismatch")
    return main, other, root_client


def save(path, data):
    with path.open("x", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)


async def run(args):
    model_overrides(args, root=True)
    output = args.output
    output.mkdir(mode=0o700, exist_ok=True, parents=True)
    if output.is_symlink() or any(output.iterdir()):
        raise ValueError("Use a new or empty private output directory")
    output.chmod(0o700)
    keys = [(g, t, i) for i in range(args.repeats) for t in args.tasks for g in args.groups]
    random.Random(30).shuffle(keys)
    slots = asyncio.Semaphore(args.concurrency)

    async def once(group, task, idx):
        async with slots:
            with TemporaryDirectory() as tmp:
                row = await trial(Path(tmp), group, task, idx, main, other, root_client=root_client,
                                  duration_scale=args.duration_scale, timeout=args.timeout)
            name = f"{group}-{task}-{idx}"
            save(output / f"{name}.json", row)
            print(name, row["ok"], row["failure_reason"], round(row["total_s"], 3), row["total_tokens"], flush=True)
            return {k: v for k, v in row.items() if k != "replies"}

    async with AsyncExitStack() as stack:
        main, other, root_client = clients(args, stack)
        with recording():
            async with asyncio.TaskGroup() as batch:
                tasks = [batch.create_task(once(*key)) for key in keys]
        save(output / "summary.json", [t.result() for t in tasks])


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_model_args(parser)
    parser.add_argument("--config-dir", type=Path, default=Path.home() / ".box-agent/config")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--groups", default=",".join(GROUPS))
    parser.add_argument("--tasks", default=",".join(TASKS))
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--duration-scale", type=float, default=1.)
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args(argv)
    for name, choices in (("groups", GROUPS), ("tasks", TASKS)):
        selected = [s.strip() for s in getattr(args, name).split(",")]
        if len(selected) != len(set(selected)) or set(selected).difference(choices):
            parser.error(f"--{name} must select distinct values from {', '.join(choices)}")
        setattr(args, name, selected)
    if any(not math.isfinite(v) or v <= 0 for v in (args.repeats, args.concurrency, args.duration_scale, args.timeout)):
        parser.error("repeats, concurrency, duration-scale and timeout must be positive")
    return args


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    asyncio.run(run(parse_args()))
