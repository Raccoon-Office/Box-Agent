"""Exercise the public CLI entry with its real plugin host and a local model double."""
import asyncio
import io
import json
import sys

import pytest

import box_agent.cli as cli
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import StreamEvent
from tests.test_orchestrator_session import call


@pytest.mark.parametrize("value", ["null", "false", "[]", "{bad: null}", "''", "17"])
def test_invalid_optional_orchestration_yaml_keeps_classic_settings(tmp_path, value):
    path = tmp_path / "config.yaml"
    path.write_text(f"api_key: test\nprofile: {value}\nworker_models: {value}\n"
                    f"agent:\n  worker_defaults: {value}\n  max_parallel_tools: 3\n")
    agent = Config.from_yaml(path).agent
    assert agent.profile == "classic" and agent.worker_models == agent.worker_defaults == {}
    assert agent.max_parallel_tools == 3


@pytest.mark.asyncio
async def test_public_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("BOX_AGENT_HOME",raising=False)
    monkeypatch.setenv("HOME",str(tmp_path / "profile"))
    config_path = tmp_path / "config.yaml"
    config_path.write_text("api_key: test\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "test.txt").write_text("PROBE-87091")
    config = Config(
        llm=LLMConfig(api_key="test",model="root"),
        agent=AgentConfig(workspace_dir=str(workspace),enable_memory=False,enable_memory_extraction=False,
                          memory_maintainer_enabled=False,worker_models={"fast":"worker"},
                          worker_defaults={"worker":"fast"}),
        tools=ToolsConfig(enable_file_tools=True, enable_bash=False, enable_todo=False,
                          enable_sub_agent=False,enable_mcp=False,enable_skills=False),
    )
    observed=[]
    class Fake:
        def __init__(self, **kwargs):
            self.model=kwargs["model"]
            self.retry_callback=None

        async def generate_stream(self, messages, tools, **kwargs):
            names = {tool.name for tool in tools}
            observed.append((self.model,names))
            last=next(m for m in reversed(messages) if m.role in ("user","tool") and
                      (m.source!="runtime" or "Runtime notification." in str(m.content)))
            if self.model=="root" and last.source=="runtime":
                text="Delivered" if "PROBE-87091" in str(last.content) else "unexpected"
            elif last.role=="tool":
                text="accepted" if self.model=="root" else str(last.content)
            elif self.model=="root" and "knowledge" in last.content:
                text="answer"
            else:
                invocation = (call("dispatch_worker", task="read",title=None) if self.model=="root"
                              else call("read_file",path="test.txt"))
                yield StreamEvent(type="finish", finish_reason="tool_use",tool_calls=[invocation])
                return
            yield StreamEvent(type="text",delta=text)
            yield StreamEvent(type="finish",finish_reason="stop")
    monkeypatch.setattr(cli.Config,"get_default_config_path",staticmethod(lambda: config_path))
    monkeypatch.setattr(cli.Config,"from_yaml",staticmethod(lambda _:config))
    monkeypatch.setattr(cli,"LLMClient",Fake)
    monkeypatch.setattr(sys,"stdin",io.StringIO("read\nknowledge\n"))
    async with asyncio.timeout(12):
        code=await cli.run_agent(workspace,profile="orchestrator",session_id="cli-test",
                                 sandbox_mode=False,verify_api=False)
    out=capsys.readouterr().out
    assert code==0
    assert "Delivered" in out and "answer" in out, out
    assert any(model=="worker" and "read_file" in tools for model,tools in observed)
    assert all(len(tools)==5 and "read_file" not in tools for model,tools in observed if model=="root")
    code=await cli.run_agent(workspace,session_id="cli-test",task="knowledge",json_summary=True,
                             sandbox_mode=False,verify_api=False)
    assert code==0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["final_content"]=="answer"



@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["", "ANSWER", "ANSWER 42"])
async def test_one_shot_keeps_prior_notifications_separate_and_returns_all_results(tmp_path, capsys, body):
    from box_agent.cli_orchestrator import run_cli
    from tests.test_delegation_contract import record
    from tests.test_orchestrator_session import Gate, current, main_model, make, _reply

    def root(step, messages, tools):
        last = next(m for m in reversed(messages) if m.source != "runtime")
        if current(messages).content == "pair" and body == "ANSWER 42":
            if last.role != "tool":
                return _reply(body, [call("list_workers")])
            return _reply("", [call("dispatch_worker", tag=k, task=k) for k in ("slow", "fast")])
        if current(messages).content == "pair" and last.role != "tool":
            return _reply(body, tool_calls=[call("dispatch_worker", tag=k, task=k)
                                      for k in ("slow", "fast")])
        return main_model(step, messages, tools)

    gate = Gate()
    session = make(tmp_path, gate, root=root)
    old = record(1)
    old.text, old.status = "OLD", "failed"
    old.artifacts.append({"rel_path": "old.csv"})
    session.store.records["D1"] = old

    async def release_later():
        await gate.started.wait()
        while not session.store.records.get("D3") or not session.store.records["D3"].delivered:
            await asyncio.sleep(.01)
        gate.release.set()

    release = asyncio.create_task(release_later())
    try:
        code = await asyncio.wait_for(run_cli(session, task="pair", json_summary=True), 6)
    finally:
        release.cancel()
        await asyncio.gather(release, return_exceptions=True)
    result = json.loads(capsys.readouterr().out)
    assert code == 0 and result["artifacts"] == [] and not old.delivered
    receipt = "[D2 · W2] slow; [D3 · W3] fast"
    first, = session._requests.values()
    assert first.result().text == body
    assert result["accepted"] == ["D2", "D3"]
    assert "OLD" not in result["final_content"] and receipt not in result["final_content"]
    assert result["final_content"].count("ANSWER") == int(bool(body))
    if body:
        assert result["final_content"].startswith(body + "\n")
        assert sum(m.content == body for m in session.histories["root"]) == 1
    assert all("finished " + name in result["final_content"] for name in ("fast", "slow"))


@pytest.mark.parametrize("json_summary", [False, True])
async def test_spoken_receipt_is_only_reply_text(tmp_path, monkeypatch, capsys, json_summary):
    from box_agent.cli_orchestrator import run_cli
    from tests.test_orchestrator_session import Gate, current, main_model, make, _reply

    spoken = "[D2 · W1] 只读 stock.txt 并返回库存编号"

    gate = Gate()

    async def root(step, messages, tools):
        if current(messages).content == "stock":
            await gate.started.wait()
            gate.release.set()
            return _reply(spoken)
        return main_model(step, messages, tools)

    session = make(tmp_path, gate, root=root)
    monkeypatch.setattr(sys, "stdin", io.StringIO("slow\nstock\n"))
    async with asyncio.timeout(5):
        assert await run_cli(session, task=None, json_summary=json_summary) == 0
    first, second = (request.result() for request in session._requests.values())
    assert first.accepted == ("D1",)
    assert second.text == spoken and second.accepted == () and second.dispatches == ()
    assert list(session.store.records) == ["D1"]
    lines = capsys.readouterr().out.splitlines()
    assert lines.count("[D1 · W1] slow — running") == 1
    assert not any(line.startswith("[D1] [D1 · W1]") for line in lines)
    assert [line for line in lines if "D2" in line] == [f"[{second.request_id[:8]}] {spoken}"]


@pytest.mark.parametrize("mode", ["interactive", "text", "json"])
async def test_cli_preserves_answers_and_reports_resumed_work(tmp_path, monkeypatch, capsys, mode):
    from box_agent.cli_orchestrator import run_cli
    from tests.test_orchestrator_session import Gate, make, _reply

    def root(step, messages, tools):
        if step == 1:
            return _reply(tool_calls=[call("dispatch_worker", task="fast", title="Read")])
        if step == 2:
            return _reply("ANSWER", [call("resume_worker", worker_id="W1", task="continue", title="Check")])
        return _reply("DONE")

    session = make(tmp_path, Gate(), root=root)
    monkeypatch.setattr(sys, "stdin", io.StringIO("start\n"))
    task = None if mode == "interactive" else "start"
    assert await run_cli(session, task=task, json_summary=mode == "json") == 0
    output = capsys.readouterr().out
    if mode == "json":
        assert json.loads(output) == dict(success=True, final_content="ANSWER\nDONE",
                                          artifacts=[], accepted=["D1", "D2"])
    else:
        lines = output.splitlines()
        assert lines.count("[D1 · W1] Read — running") == 1
        assert lines.count("[D2 · W1] Check — running") == 1
        assert "[D1] [D1 · W1]" not in output and output.count("ANSWER") == 1
        replies = [line for line in lines if not line.startswith(
            ("Orchestrator ready.", "[D1 · W1] Read — ", "[D2 · W1] Check — ")
        )]
        assert replies == (["[D1] ANSWER", "[D2] DONE"] if mode == "interactive" else ["ANSWER", "DONE"])


@pytest.mark.parametrize("mode", ["interactive", "text", "json"])
@pytest.mark.parametrize("suppress", [True, False])
async def test_filtered_dispatch_cli_never_reconstructs_title(tmp_path, monkeypatch, capsys, mode, suppress):
    from box_agent.cli_orchestrator import run_cli
    from tests.test_orchestrator_session import Gate, filtered_dispatch_session

    gate = Gate()
    gate.release.set()
    session = filtered_dispatch_session(tmp_path, gate, suppress)
    monkeypatch.setattr(sys, "stdin", io.StringIO("work\n"))
    task = None if mode == "interactive" else "work"
    assert await run_cli(session, task=task, json_summary=mode == "json") == 0
    first, = session._requests.values()
    assert first.result().accepted == ("D1",) and first.result().ack_body is None
    output = capsys.readouterr().out
    if mode == "json":
        assert json.loads(output) == dict(success=True, final_content="safe\nDONE", artifacts=[], accepted=["D1"])
    else:
        # Registration emits live state before the tool result goes through the Hook.
        lines = output.splitlines()
        assert lines.count("[D1 · W1] SECRET — running") == 1
        replies = [line for line in lines if not line.startswith(("Orchestrator ready.", "[D1 · W1] SECRET — "))]
        assert replies == (["[D1] safe", "[D1] DONE"] if mode == "interactive" else ["safe", "DONE"])
