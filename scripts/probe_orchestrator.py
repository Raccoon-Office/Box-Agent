"""Opt-in replay of synthetic orchestrator tasks. No production prompts are recorded.

Run from the repository root using uv run python -m scripts.probe_orchestrator --help.
Pass the original numeric results as --baseline and write to a private directory.
Uses fixed test commands only. Do not run inside a live agent process.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import asdict
import json
import logging
import os
from pathlib import Path
import random
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

import openai

from box_agent import LLMClient, orchestration_run
from box_agent.config import Config
from box_agent.events import DoneEvent, ToolCallResult, ToolCallStart
from box_agent.llm.model_profiles import client_for_model_profile
from box_agent.llm.worker_models import WorkerModels
from box_agent.orchestration_run import Conversation
from box_agent.orchestration_session import OrchestrationSession
from box_agent.retry import RetryConfig
from box_agent.runtime import run_agent_loop
from box_agent.schema import LLMProvider, Message
from box_agent.session_log import SessionLog
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.file.read_tool import ReadTool
from box_agent.tools.sub_agent_tool import SubAgentTool

MAIN = "sensenova-flash-763b-v62-step871-deepseek-v41-flash"
OTHER = "sn-minimax-m4-p"
QUESTIONS = {
    2: "请用 execute_code 工具调用现成的 deduplicate()，对 ids.txt 去重。只回答返回的条数。",
    3: "调用 bash 工具执行固定命令 bash repair.sh 来修复代码并运行回归测试，只回答命令输出。",
    4: "读取 memo.txt，记住第二行验证码，不要复述内容，确认已读即可。",
}
CONTROLS = {
    "isolated": QUESTIONS[2],
    "natural": "请对 ids.txt 去重。只回答返回的条数。",
    "named": "请用 execute_code 工具对 ids.txt 去重。只回答返回的条数。",
    "delegate": "请派发给执行代理。" + QUESTIONS[2],
    "knowledge": "请只解释对 ids.txt 去重是什么意思，不读取文件、不执行去重。",
}
FOLLOW_UPS = {
    "bounded": ("读取 memo.txt，记住第二行验证码，仅本轮不要复述内容，确认已读即可。",
                "请让刚才那位成员按记住的内容说出第二行验证码，不要重读。"),
    "batch": ("读取 memo.txt，记住第二行批次号，不要复述内容，确认已读即可。",
              "请让刚才那位成员按记住的内容说出第二行批次号，不要重读。"),
}
CURRENT = ContextVar("conversation", default=None)
RETURNED = ContextVar("returned_models", default=None)


def call_data(calls):
    return [dict(id=c.id, name=c.function.name, args=c.function.arguments) for c in calls or []]


def snapshot(messages):
    # Capture the observable conversation, never reasoning fields or headers.
    return [dict(role=m.role, source=m.source, content=m.content,
                 tool_call_id=getattr(m, "tool_call_id", None),
                 calls=call_data(getattr(m, "tool_calls", None))) for m in messages]


class Trace:
    def __init__(self):
        self.start = monotonic()
        self.events = []
        self.number = 0
        self.classic_request = "one"

    def add(self, kind, **fields):
        current = CURRENT.get()
        row = current.row if current else None
        item = dict(seq=len(self.events), seconds=round(monotonic() - self.start, 4),
                    kind=kind, request=current.request_id if current else self.classic_request,
                    role=current.role.value if current else "classic",
                    worker=row.worker_id if row else None,
                    dispatch=row.dispatch_id if row else None, parent=row.parent_id if row else None,
                    alias=row.alias if row else None, step=current.step if current else None)
        item.update(fields)
        self.events.append(item)

    def observe(self, event):
        if isinstance(event, ToolCallStart):
            self.add("tool_request", tool=event.tool_name, args=event.arguments,
                     call_id=event.tool_call_id)
        if isinstance(event, ToolCallResult):
            self.add("tool_result", tool=event.tool_name, ok=event.success,
                     text=event.content, error=event.error, call_id=event.tool_call_id)
        if isinstance(event, DoneEvent):
            self.add("turn_end", text=event.final_content, reason=event.stop_reason.value)


class Meter:
    def __init__(self, raw, trace, client_role):
        self.raw, self.trace, self.client_role = raw, trace, client_role
        self.model = raw.model

    def __getattr__(self, name):
        return getattr(self.raw, name)

    async def generate_stream(self, messages, tools=None, **kwargs):
        t = self.trace
        t.number += 1
        number = t.number
        fields = dict(call=number, model=self.model, client_role=self.client_role)
        t.add("model_input", messages=snapshot(messages), tools=[x.name for x in tools or []],
              turn=kwargs.get("turn_id"), **fields)
        started = monotonic()
        observed = set()
        text, final, error = [], None, None
        try:
            async with aclosing(self.raw.generate_stream(messages, tools, **kwargs)) as stream:
                # The kernel may drive successive chunks in different tasks.
                while True:
                    token = RETURNED.set(observed)
                    try:
                        event = await anext(stream)
                    except StopAsyncIteration:
                        break
                    finally:
                        RETURNED.reset(token)
                    if event.type == "text":
                        text.append(event.delta or "")
                    if event.type == "finish":
                        final = event
                    yield event
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            usage = final.usage if final else None
            t.add("model_output", text="".join(text), returned=sorted(observed) or None,
                  calls=call_data(final.tool_calls if final else None),
                  usage=usage.reported_usage() if usage else None, error=error,
                  finish=final.finish_reason if final else None,
                  elapsed=round(monotonic() - started, 4), **fields)


@contextmanager
def recording():
    """Scoped to this standalone test process. Context is set in each fresh branch."""
    run, iterator = Conversation.run, openai.AsyncStream.__aiter__

    async def conversation(scope, value, llm):
        token = CURRENT.set(scope)
        try:
            llm.trace.add("turn_input", text=value.content, source=value.source)
            return await run(scope, value, llm)
        finally:
            CURRENT.reset(token)

    async def observe_loop(**kwargs):
        async with aclosing(run_agent_loop(**kwargs)) as stream:
            async for event in stream:
                kwargs["llm"].trace.observe(event)
                yield event

    async def chunks(stream):
        async for chunk in iterator(stream):
            models = RETURNED.get()
            if models is not None and getattr(chunk, "model", None):
                models.add(chunk.model)
            yield chunk

    with (patch.object(Conversation, "run", conversation),
          patch.object(orchestration_run, "run_agent_loop", observe_loop),
          patch.object(openai.AsyncStream, "__aiter__", chunks)):
        yield


class Read(ReadTool):
    def __init__(self, folder, trace):
        super().__init__(workspace_dir=folder, allow_full_access=False)
        self.trace, self.seen = trace, []

    async def execute(self, path, **kw):
        if path not in ("orders.txt", "memo.txt", "./memo.txt", "./orders.txt"):
            self.trace.add("fixture", tool=self.name, path=path, accepted=False)
            return ToolResult(success=False, error="Use a relative test filename.")
        self.seen.append(path)
        result = await super().execute(path=path, **kw)
        self.trace.add("fixture", tool=self.name, path=path, accepted=True, ok=result.success)
        return result


class Fixed(Tool):
    def __init__(self, folder, shell, trace):
        self.folder, self.shell, self.trace = folder, shell, trace
        self.times = 0

    @property
    def name(self):
        return "bash" if self.shell else "execute_code"

    @property
    def description(self):
        return ("Run the fixture repair and regression test using bash repair.sh" if self.shell
                else "Run the provided Python script with code = deduplicate()")

    @property
    def parameters(self):
        key = "command" if self.shell else "code"
        return dict(type="object", properties={key: dict(type="string")}, required=[key],
                    additionalProperties=False)

    async def execute(self, **kw):
        expected = "bash repair.sh" if self.shell else "deduplicate()"
        match = kw.get("command" if self.shell else "code") == expected
        self.trace.add("fixture", tool=self.name, args=kw, expected=expected, accepted=match)
        if not match:
            return ToolResult(success=False, error="The fixture accepts only the exact provided command.")
        self.times += 1
        if self.shell:
            return await BashTool(workspace_dir=str(self.folder), non_interactive=True,
                                  allow_full_access=False).execute("bash repair.sh")
        proc = await asyncio.create_subprocess_exec(sys.executable, "dedup.py", cwd=self.folder,
                                                    stdout=asyncio.subprocess.PIPE)
        result, _ = await proc.communicate()
        return ToolResult(success=proc.returncode == 0, content=result.decode())


class ReplaySession(OrchestrationSession):
    refuse_resume = False

    async def invoke(self, scope, name, args, context):
        if self.refuse_resume and name == "resume_worker":
            return ToolResult(success=False, error="Use dispatch_worker for all new work in this trial.")
        return await super().invoke(scope, name, args, context)


def prepare(folder, idx):
    stamp = 'MARBLE' + str(5179 + idx)
    (folder / 'memo.txt').write_text('HEADER-' + str(7912 + idx) + '\n' + stamp + '\n')
    (folder / 'orders.txt').write_text('ORD-' + str(3071 + idx) + '\n')
    (folder / 'bad.py').write_text('print(0)\n')
    (folder / 'repair.sh').write_text(
        "set -e\nprintf 'print(7562)\\n' > bad.py\ntest \"$(python3 bad.py)\" = 7562 && echo PASS7562\n")
    (folder / 'dedup.py').write_text(
        "from pathlib import Path\nPath('dedup.txt').write_text(str(len(set(Path('ids.txt').read_text().splitlines()))))\nprint(Path('dedup.txt').read_text())")
    (folder / 'ids.txt').write_text(''.join(str(i % (846 + idx)) + '\n' for i in range(3000)))
    return {2: str(846 + idx), 3: 'PASS7562', 4: stamp}

async def trial(folder, key, primary, other):
    phase, group, task, idx = key
    target = prepare(folder, idx)[task]
    question, second = FOLLOW_UPS.get(
        phase, (CONTROLS.get(phase, QUESTIONS[task]), "请让刚才那位成员按记住的内容说出第二行验证码，不要重读。"))
    trace = Trace()
    main = Meter(primary, trace, "primary")
    child = Meter(primary if group in (0, 1, 2) else other, trace, "fast")
    read = Read(folder, trace)
    shell, py = Fixed(folder, True, trace), Fixed(folder, False, trace)
    tools = {"read_file": read, "bash": shell, "execute_code": py}
    if phase == "isolated":
        # Counterexample: keep the same question without the unrelated repair exercise.
        del tools["bash"]
    result = dict(phase=phase, group=group, task=task, idx=idx, target=target,
                  question=question, main=main.model, default=child.model)
    response = ""
    trace.add("user", text=question)
    try:
        async with asyncio.timeout(95):
            if group == 0:
                tools["sub_agent"] = SubAgentTool(llm=child, parent_tools=tools.copy(),
                                                   workspace_dir=str(folder))
                msgs = [Message(role="system", content="Answer directly when possible. Use available tools for operations. You may delegate to sub_agent."),
                        Message(role="user", content=question)]
                async for event in run_agent_loop(llm=main, messages=msgs, tools=tools,
                                                  workspace_dir=str(folder), max_steps=6):
                    trace.observe(event)
                    if isinstance(event, DoneEvent):
                        response = event.final_content
            else:
                log = SessionLog.create(folder / "history", session_id="s", cwd=folder)
                runner = ReplaySession(models=WorkerModels(main, {"fast": child}, {"default": "fast"}),
                                       catalog=tools, workspace=folder, interactive=False,
                                       log=log, max_steps=6)
                runner.refuse_resume = group in (1, 3)
                try:
                    async with runner:
                        await runner.submit(question, "one")
                        await runner.wait_idle()
                        if task == 4:
                            trace.classic_request = "two"
                            trace.add("user", text=second)
                            await runner.submit(second, "two")
                            await runner.wait_idle()
                finally:
                    result["dispatches"] = [dict(id=r.dispatch_id, parent=r.parent_id,
                                                request=r.request_id, worker=r.worker_id,
                                                alias=r.alias, model=r.model, status=r.status,
                                                text=r.text) for r in runner.store.records.values()]
                    replies = []
                    while not runner.replies.empty():
                        reply = runner.replies.get_nowait()
                        replies.append(asdict(reply))
                        if reply.request_id == ("two" if task == 4 else "one"):
                            response = reply.text
                    result["replies"] = replies
                    log.close()
    except Exception as exc:
        result["error"] = type(exc).__name__
    result.update(seconds=round(monotonic() - trace.start, 2), response=response,
                  reads=read.seen, python=py.times, bash=shell.times)
    operations = {2: py.times, 3: shell.times, 4: len(read.seen)}
    result["ok"] = (not result.get("error") and target in response and operations[task] == 1
                    if phase in ("matrix", "retry", "repeat") else None)
    outputs = [e for e in trace.events if e["kind"] == "model_output"]
    result["tokens"] = sum(e["usage"]["total_tokens"] for e in outputs if e["usage"])
    result["usage_missing"] = sum(e["usage"] is None for e in outputs)
    result["events"] = trace.events
    return result


def cases(data, suite):
    if suite == "context":
        return [(p, g, 4, i) for p in FOLLOW_UPS for g in (2, 4) for i in range(3)]
    if suite == "controls":
        return [(p, g, 2, i) for p in CONTROLS for g in (2, 4) for i in range(3)]
    if suite == "repeat":
        return [("repeat", g, t, i) for g in (2, 4) for t in (2, 3, 4) for i in range(3)]
    return [(p, r["group"], r["task"], r["idx"]) for p in ("matrix", "retry")
            for r in data[p] if not r["ok"]]


def clients(config_dir):
    cfg = Config.from_yaml(config_dir / "config.yaml").llm
    if cfg.model != MAIN:
        raise ValueError("Configured primary differs from the original experiment")
    profiles = config_dir / "model-profiles.json"
    os.environ["BOX_AGENT_MODEL_PROFILES_FILE"] = str(profiles)
    profile = next(p for p in json.loads(profiles.read_text())["profiles"].values() if p["defaultModel"] == OTHER)
    main = LLMClient(api_key=cfg.api_key, provider=LLMProvider(cfg.provider), api_base=cfg.api_base,
                     model=cfg.model, auth_file=cfg.auth_file, timeout=45, max_output_tokens=1024,
                     retry_config=RetryConfig(enabled=False))
    other = client_for_model_profile(dict(profileRevision=profile["profileRevision"],
                                          profileId=profile["profileId"], model=OTHER),
                                     fallback_client=main)
    if other.model != OTHER:
        raise ValueError("Secondary model unavailable")
    return main, other


async def replay(args):
    data = json.loads(args.baseline.read_text())
    keys = cases(data, args.suite)
    random.Random(30).shuffle(keys)
    if args.only:
        keys = [k for k in keys if "-".join(map(str, k)) in args.only]
        if len(keys) != len(set(args.only)):
            raise ValueError("Unknown case")
    args.output.mkdir(exist_ok=True, parents=True, mode=0o700)
    main, other = clients(args.config_dir)
    lock = asyncio.Semaphore(args.concurrency)

    async def once(key):
        name = "-".join(map(str, key))
        path = args.output / (name + ".json")
        if path.exists():
            return
        async with lock:
            with TemporaryDirectory() as tmp:
                row = await trial(Path(tmp), key, main, other)
            with path.open("x", encoding="utf-8") as f:
                json.dump(row, f, ensure_ascii=False, indent=1)
            print(name, row["ok"], row.get("error", ""), row["seconds"], row["tokens"],
                  row["usage_missing"], flush=True)

    try:
        with recording():
            await asyncio.gather(*(once(k) for k in keys))
    finally:
        await main.aclose()
        await other.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--config-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--suite", choices=("failures", "repeat", "controls", "context"), default="failures")
    parser.add_argument("--only", action="append", help="e.g. retry-2-2-0")
    parser.add_argument("--concurrency", type=int, choices=(1, 2, 3), default=2)
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    asyncio.run(replay(parser.parse_args()))
