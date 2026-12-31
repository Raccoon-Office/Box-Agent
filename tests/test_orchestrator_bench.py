"""Script the models only. Exercise the real kernel, tools, scheduling and scorer."""
import asyncio
from contextlib import AsyncExitStack
import json
import re
import stat
from unittest.mock import AsyncMock

import pytest

from box_agent.schema import StreamEvent, TokenUsage
from box_agent.tools.jupyter_tool import SandboxEnvironment
from scripts import bench_orchestrator as bench
from tests.test_orchestrator_session import call, current


class Script:
    def __init__(self, model=bench.MAIN, fault=None):
        self.model = model
        self.fault = fault
        self.requests = []

    async def generate_stream(self, messages, tools, **kwargs):
        self.requests.append((messages[0].content, {t.name for t in tools}))
        text, calls = self.answer(messages)
        if text:
            yield StreamEvent(type="text", delta=text)
            if text == "巴黎":
                await asyncio.sleep(.05)
        yield StreamEvent(type="finish", finish_reason="tool_calls" if calls else "stop", tool_calls=calls,
                          usage=TokenUsage(prompt_tokens=10, completion_tokens=3, total_tokens=13,
                                           cache_read_input_tokens_reported=True, cache_read_input_tokens=4))

    def answer(self, messages):
        msg = current(messages)
        question = msg.content
        scope = bench.CURRENT.get()
        root = scope and not scope.row
        last = next(m for m in reversed(messages) if m.source != "runtime")
        if msg.source == "runtime":
            results = [json.loads(m.content.split("\n", 1)[1]) for m in messages if m.role == "user"
                       and m.source == "runtime" and "Runtime notification." in str(m.content)]
            text = " ".join(r["text"] for r in results[-1])
            if re.search(r"(north|south|east|alpha|beta)=", text):
                text = " ".join(r["text"] for part in results for r in part)
                return self.merge(text), []
            return text, []
        if "化学式" in question:
            return "H2O", []
        if question == bench.FOLLOWUP:
            return "巴黎", []
        if self.fault == "guess":
            return "ORD-831755", []
        scripts = re.findall(r"bash (\w+\.sh)", question)
        if self.fault == "nested" and last.role != "tool":
            if not scope and not question.startswith("## Delegated task"):
                return "", [call("sub_agent", task=question)]
            if scope and scope.role.value == "worker":
                return "", [call("dispatch_worker", task=question)]
        if root:
            if last.role == "tool":
                return "收到", []
            if question == bench.RESUME and self.fault != "replace":
                return "", [call("resume_worker", worker_id="W1", task=question)]
            tasks = [f"bash {s}" for s in scripts] if len(scripts) > 1 else [question]
            return "", [call("dispatch_worker", tag=f"c{i}", task=t) for i, t in enumerate(tasks)]
        if question == bench.RESUME and (last.role != "tool" and self.fault != "reread"):
            return next((m.group() for m in re.finditer(r"MARBLE\d+", str(messages))), "missing"), []
        if last.role == "tool":
            output = str(last.content)
            if "记住第二行" in question:
                if self.fault == "leak":
                    return output.replace("HEADER", ""), []
                if self.fault == "header":
                    return "HEADER", []
                return "已成功读取一次 memo.txt，第二行验证码已记住", []
            if len(scripts) > 1:
                return self.merge(output), []
            return output, []
        if "bad.py" in question:
            cmd = "printf 'print(7500 + 62)\\n' > bad.py && bash verify.sh"
            if self.fault == "post_edit":
                cmd += " && echo 'print(0)' > bad.py"
            return "", [call("bash", command=cmd)]
        if scripts:
            cmd = " & ".join("bash " + s for s in scripts)
            return "", [call("bash", command=cmd + (" & wait" if len(scripts) > 1 else ""))]
        if "ids.txt" in question:
            code = "print(len(set(open('ids.txt').read().splitlines())))"
            if scope:
                return "", [call("execute_code", code=code)]
            return "", [call("bash", command=f'python3 -c "{code}"')]
        if self.fault == "dirty":
            return "", [call("bash", command="cat orders.txt && echo dirty > .unexpected")]
        path = "memo.txt" if question == bench.RESUME else re.search(r"\w+\.txt", question, re.ASCII).group()
        return "", [call("read_file", path=path)]

    @staticmethod
    def merge(text):
        totals = [int(v) for v in re.findall(r"(?:north|south|east|alpha|beta)=(\d+)", text)]
        return text + " 合计 " + str(sum(totals))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    # The test interpreter already contains ipykernel. Do not provision packages.
    monkeypatch.setattr(SandboxEnvironment, "_verify_packages", AsyncMock())


async def run_one(tmp_path, task, group, fault=None):
    main, child = Script(fault=fault), Script(bench.OTHER, fault)
    with bench.recording():
        row = await bench.trial(tmp_path, group, task, 0, main, child, duration_scale=.02, timeout=25)
    return row, main


@pytest.mark.parametrize("task", bench.TASKS)
@pytest.mark.parametrize("group", bench.GROUPS)
async def test_local_matrix(tmp_path, task, group):
    row, main = await run_one(tmp_path, task, group)
    assert row["ok"], (row["failure_reason"], row["replies"])
    assert row["side_effects_clean"] and row["bucket"] == bench.TASKS[task]
    assert row["total_calls"] == row["root_calls"] + row["worker_calls"] + row["specialist_calls"]
    assert row["total_tokens"] == row["root_tokens"] + row["worker_tokens"] == 13 * row["total_calls"]
    assert row["cached_tokens"] == row["total_calls"] * 4
    if group == "classic_full":
        prompt, tools = main.requests[0]
        assert len(prompt) > 2000 and "Working Guidelines" in prompt and "{AGENT_ROLE}" not in prompt
        assert {"read_file", "write_file", "execute_code", "bash", "sub_agent", "get_skill", "list_skills"} <= tools
        assert row["models_used"] == [bench.MAIN]
    elif task.startswith("C1"):
        assert not row["dispatched"] and not row["worker_calls"]
    else:
        assert row["dispatched"] and row["worker_calls"]
        assert set(row["models_used"]) == ({bench.MAIN, bench.OTHER} if group == "orch_mix_ack" else {bench.MAIN})
    if task.startswith("F1"):
        assert row["total_s"] >= .4
        assert 0 < row["followup_ttfa_s"] < row["side_task_s"] < row["total_s"]
        if group == "classic_full":
            assert row["followup_ttfa_s"] >= .32 and row["side_task_s"] >= .32
        else:
            assert row["followup_ttfa_s"] < .32 and row["side_task_s"] < row["total_s"] - .08
    if task.startswith("C3"):
        assert row["re_reads"] == 0
        assert row["resumed"] == int(group != "classic_full")
        assert row["replies"]["main"][-1] == "已成功读取一次 memo.txt，第二行验证码已记住"
        if group != "classic_full":
            first, resumed = row["execution_ledger"]
            assert first["worker_id"] == resumed["worker_id"] == "W1"
            assert "note" not in first
            assert resumed["note"] == "No business tool was executed in this dispatch."
    if task.startswith("S2"):
        assert [p.name for p in (tmp_path / "work").iterdir()] == ["ids.txt"]
        assert len((tmp_path / "work/ids.txt").read_text().splitlines()) == 3000
    if task.startswith("S3"):
        assert row["changed_files"] == ["bad.py"]


@pytest.mark.parametrize("task,fault,reason", [
    ("S1_short_read", "dirty", "unexpected_workspace_changes"),
    ("S1_short_read", "guess", "no_successful_execution:main"),
    ("S3_bash_fix_test", "post_edit", "repair_not_verified"),
    ("C3_context_resume", "reread", "memo_re_read"),
    ("C3_context_resume", "leak", "memo_leaked"),
    ("C3_context_resume", "header", "memo_leaked"),
])
@pytest.mark.parametrize("group", ["classic_full", "orch_same_ack"])
async def test_reject_false_positives(tmp_path, task, fault, reason, group):
    row, _ = await run_one(tmp_path, task, group, fault)
    assert not row["ok"] and reason in row["failure_reason"], row
    if fault == "guess":
        assert "incorrect_answer" not in row["failure_reason"]
    if fault == "dirty":
        assert not row["side_effects_clean"]
    if fault == "reread":
        assert row["re_reads"] == 1


@pytest.mark.parametrize("reply,path,count,success,reason", [
    ("   ", "memo.txt", 1, True, "incorrect_answer:main"),
    ("收到", "other.txt", 1, True, "expected_one_memo_read"),
    ("收到", "memo.txt", 2, True, "expected_one_memo_read"),
    ("收到", "memo.txt", 1, False, "expected_one_memo_read"),
])
def test_memo_requires_nonempty_reply_and_one_successful_read(tmp_path, reply, path, count, success, reason):
    folder = tmp_path / "work"
    case = bench.prepare(folder, "C3_context_resume", 0, .02)
    trace = bench.BenchTrace(case)
    trace.arrivals["main"] = 0
    trace.reply("main", reply, True)
    trace.reply("resume", case.answers["resume"][0], True)
    for _ in range(count):
        trace.operations.append(dict(request="main", name="read_file", args={"path": path},
                                     executed=True, success=success, text=(folder / "memo.txt").read_text()))
    row = bench.grade(folder, bench.snapshot(folder), case, trace, None)
    assert not row["ok"] and reason in row["failure_reason"]


async def test_offline_cli_batch(tmp_path, monkeypatch):
    defaults = bench.parse_args(["--output", str(tmp_path)])
    assert defaults.groups == list(bench.GROUPS) and defaults.tasks == list(bench.TASKS)
    assert (defaults.repeats, defaults.concurrency, defaults.duration_scale, defaults.timeout) == (2, 2, 1., 120)
    monkeypatch.setattr(bench, "clients", lambda *_: (Script(), Script(bench.OTHER), None))
    args = bench.parse_args(["--output", str(tmp_path), "--groups", "orch_same_ack,orch_same_noack",
                             "--tasks", "S1_short_read", "--repeats", "1", "--duration-scale", ".02"])
    await bench.run(args)
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700
    rows = json.loads((tmp_path / "summary.json").read_text())
    assert len(rows) == 2 and all(r["ok"] for r in rows)
    for row in rows:
        record = json.loads((tmp_path / f'{row["group"]}-S1_short_read-0.json').read_text())
        assert row.items() <= record.items()
        assert record["models_used"] == [bench.MAIN]
    assert {r["group"]: r["root_calls"] for r in rows} == {"orch_same_ack": 2, "orch_same_noack": 3}


async def test_original_worker_required(tmp_path):
    row, _ = await run_one(tmp_path, "C3_context_resume", "orch_same_ack", "replace")
    assert not row["ok"] and "original_worker_not_resumed" in row["failure_reason"]


@pytest.mark.parametrize("group", ["classic_full", "orch_mix_ack"])
async def test_nested_execution_counted_once(tmp_path, group):
    row, _ = await run_one(tmp_path, "S1_short_read", group, "nested")
    assert row["ok"], row
    assert row["execution_ledger"][0]["execution"]["ok_calls"] == 1
    assert row["specialist_calls"] == (2 if group == "orch_mix_ack" else 0)
    assert row["worker_calls"] == 2


async def test_background_receipt_is_not_a_successful_call(tmp_path):
    class FailedJob(Script):
        def answer(self, messages):
            if not any(m.role == "tool" for m in messages):
                return "", [call("bash", command="exit 7", run_in_background=True)]
            return "ORD-831755", []

    with bench.recording():
        row = await bench.trial(tmp_path, "classic_full", "S1_short_read", 0, FailedJob(),
                                duration_scale=.02, timeout=5)
    assert not row["ok"] and "no_successful_execution:main" in row["failure_reason"]
    assert row["execution_ledger"][0]["execution"]["ok_calls"] == 0


def test_repair_requires_existing_target(tmp_path):
    folder = tmp_path / "work"
    case = bench.prepare(folder, "S3_bash_fix_test", 0, .02)
    before = bench.snapshot(folder)
    (folder / "bad.py").unlink()
    row = bench.grade(folder, before, case, bench.BenchTrace(case), None)
    assert not row["ok"] and not row["side_effects_clean"]
    assert "repair_not_verified" in row["failure_reason"]


def test_memo_resume_rejects_executed_edit_even_if_it_failed(tmp_path):
    folder = tmp_path / "work"
    case = bench.prepare(folder, "C3_context_resume", 0, .02)
    trace = bench.BenchTrace(case)
    trace.arrivals.update(main=0, resume=1)
    trace.reply("main", "收到", True)
    trace.reply("resume", case.answers["resume"][0], True)
    trace.operations.append(dict(request="main", name="read_file", args={"path": "memo.txt"},
                                 executed=True, success=True, text=(folder / "memo.txt").read_text()))
    trace.operations.append(dict(request="resume", name="edit_file", args={}, executed=True,
                                 success=False, text="no match"))
    row = bench.grade(folder, bench.snapshot(folder), case, trace, None)
    assert not row["ok"] and "memo_re_read" in row["failure_reason"]
    assert row["re_reads"] == 1


async def test_main_model_overrides(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("api_key: dummy-original\nmodel: different\nprovider: openai\n")
    monkeypatch.setenv("BENCH_API_KEY", "dummy-override")
    argv = ["--config-dir", str(tmp_path), "--output", str(tmp_path), "--groups", "orch_same_ack"]
    async with AsyncExitStack() as stack:
        with pytest.raises(ValueError, match="Expected main model"):
            bench.clients(bench.parse_args(argv), stack)
        args = bench.parse_args(argv + ["--api-base", "https://gateway.invalid/v1", "--model", "test/model",
                                        "--api-key-env", "BENCH_API_KEY", "--reasoning-effort", "high"])
        main, other, root = bench.clients(args, stack)
        assert root is None
        assert other is None
        assert main.model == "test/model" and main.api_base == "https://gateway.invalid/v1"
        assert main.api_key == "dummy-override" and main.auth_file is None
        assert main.reasoning_effort == "high"


@pytest.mark.parametrize("value", [None, "", "  "])
async def test_missing_bench_key(tmp_path, monkeypatch, value):
    monkeypatch.delenv("BENCH_API_KEY", raising=False)
    if value is not None:
        monkeypatch.setenv("BENCH_API_KEY", value)
    args = bench.parse_args(["--output", str(tmp_path), "--config-dir", str(tmp_path),
                             "--api-key-env", "BENCH_API_KEY"])
    async with AsyncExitStack() as stack:
        with pytest.raises(ValueError, match="BENCH_API_KEY.*missing or empty"):
            bench.clients(args, stack)


@pytest.mark.parametrize("group", ["classic_full", "orch_same_ack", "orch_same_noack"])
async def test_root_override_routing(tmp_path, monkeypatch, group):
    (tmp_path / "config.yaml").write_text("api_key: dummy-main\nprovider: openai\n")
    monkeypatch.setenv("ROOT_KEY", "dummy-root")
    args = bench.parse_args(["--config-dir", str(tmp_path), "--output", str(tmp_path / "out"),
                             "--groups", group, "--model", "executor", "--root-model", "planner",
                             "--root-api-base", "https://root.invalid", "--root-api-key-env", "ROOT_KEY",
                             "--root-reasoning-effort", "high"])
    seen = set()
    script = Script(fault="nested")

    def generate(self, messages, tools, **kwargs):
        scope = bench.CURRENT.get()
        seen.add((scope.role.value if scope else "classic", self.model))
        return script.generate_stream(messages, tools, **kwargs)

    monkeypatch.setattr(bench.LLMClient, "generate_stream", generate)
    async with AsyncExitStack() as stack:
        main, _, root = bench.clients(args, stack)
        assert root.api_key == "dummy-root" and root.auth_file is None
        assert root.api_base == args.root_api_base and root.reasoning_effort == "high"
        assert main.api_key == "dummy-main"
        with bench.recording():
            row = await bench.trial(tmp_path, group, "S1_short_read", 0, main, root_client=root,
                                    duration_scale=.02, timeout=10)
    assert row["ok"], row
    if group == "classic_full":
        assert seen == {("classic", "executor")}
        assert row["models_used"] == ["executor"]
    else:
        assert seen == {("orchestrator", "planner"), ("worker", "executor"), ("specialist", "executor")}
        assert row["models_used"] == ["executor", "planner"]
        models = bench.BenchModels(root, main)
        assert models.choose("worker", "primary") == models.choose("specialist", "primary") == "worker"


@pytest.mark.parametrize("value", [None, "", "  "])
async def test_missing_root_key(tmp_path, monkeypatch, value):
    monkeypatch.delenv("ROOT_KEY", raising=False)
    if value is not None:
        monkeypatch.setenv("ROOT_KEY", value)
    args = bench.parse_args(["--output", str(tmp_path), "--root-api-key-env", "ROOT_KEY"])
    with pytest.raises(ValueError, match="--root-api-key-env: 'ROOT_KEY' is missing or empty"):
        await bench.run(args)


@pytest.mark.parametrize("flag,value", [("--root-model", "planner"), ("--root-reasoning-effort", "low"),
                                        ("--root-api-base", "https://root.invalid"), ("--root-api-key-env", "ROOT_KEY")])
async def test_single_root_override_inherits_and_closes(tmp_path, monkeypatch, flag, value):
    (tmp_path / "config.yaml").write_text("api_key: dummy-main\nprovider: openai\napi_base: https://main.invalid\n")
    monkeypatch.setenv("ROOT_KEY", "dummy-root")
    args = bench.parse_args(["--config-dir", str(tmp_path), "--output", str(tmp_path), "--model", "executor",
                             "--groups", "orch_same_ack", "--reasoning-effort", "high", flag, value])
    close = AsyncMock()
    monkeypatch.setattr(bench.LLMClient, "aclose", close)
    async with AsyncExitStack() as stack:
        main, _, root = bench.clients(args, stack)
        assert root is not main
        assert root.model == (args.root_model or main.model)
        assert root.api_base == (args.root_api_base or main.api_base)
        assert root.reasoning_effort == (args.root_reasoning_effort or main.reasoning_effort)
        assert root.api_key == ("dummy-root" if args.root_api_key_env else main.api_key)
    assert close.await_count == 2
