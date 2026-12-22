"""Offline Todo checks and optional SenseNova runs on desktop demos.

Run with uv run python -m scripts.eval_todo. No shell, network tools,
skills or real user files are available to the agent. Output is private to a
new temporary directory. Only the selected demo prompts are used as inputs.
"""
import argparse
import asyncio
import json
import logging
import tempfile
import time
from collections import Counter
from pathlib import Path

from box_agent.agent import Agent
from box_agent.config import AgentConfig, Config, ToolsConfig
from box_agent.events import DoneEvent, ErrorEvent, LLMOutputEvent, ToolCallResult, ToolCallStart
from box_agent.llm.llm_wrapper import LLMClient
from box_agent.retry import RetryConfig
from box_agent.schema import LLMProvider
from box_agent.session_assembly import build_session_prompt
from box_agent.session_log import SessionLog
from box_agent.tools.setup import add_workspace_tools
from box_agent.tools.todo_tool import TodoStore, TodoWriteTool

# Use stable case IDs, not the current display order of the rotating catalog.
CASES = {
    "logistics": ("9770e396-e631-479d-a124-62c49cd3a8b7", "csv"),
    "meeting": ("9cdbe3a6-cd36-438f-8e9b-0e07210a3eae", "csv"),
    "study": ("d6c50859-81df-431e-b97c-7630204e5897", "ics"),
    "flow": ("757a6baf-4372-42a4-8008-03ded628210f", "svg"),
    "evidence": ("2bc15eb0-b9e8-4869-a54f-75f1b0ff5bbc", "svg"),
    "school": ("4f0e0bd7-83ad-49e0-bd5e-021b39ec4b8b", "html"),
}
SENSENOVA_DIRECT = "https://token.sensenova.cn/v1"


def request_model(llm):
    """Translate the desktop ID only for the equivalent direct SenseNova endpoint."""
    if (llm.api_base or "").rstrip("/") == SENSENOVA_DIRECT and llm.model == "sn-sensenova-6-8-flash-lite":
        return "sensenova-6.8-flash-lite"
    return llm.model


def examples(catalog):
    data = json.loads(catalog.read_text(encoding="utf-8"))
    return {e["id"]: e for c in data["payload"]["categories"] for e in c["examples"]}


async def replay(catalog):
    """Check active-item limits and atomic handoffs without an LLM."""
    counts = Counter()
    for sample in catalog.values():
        steps = sample.get("executionFlow") or []
        if len(steps) < 2:
            counts["skipped"] += 1
            continue
        counts["flows"] += 1
        todos = [{"task": text, "status": "pending"} for text in steps]
        first = TodoWriteTool(TodoStore())
        result = await first.invoke({"action": "create", "todos": todos})
        counts["all_pending_accepted"] += result.success
        store = TodoStore()
        writer = TodoWriteTool(store)
        todos[0]["status"] = "in_progress"
        result = await writer.invoke({"action": "create", "todos": todos})
        if not result.success:
            raise ValueError((sample["name"], result.error))
        for current in range(1, len(steps)):
            finish = {"id": str(current), "status": "completed"}
            start = {"id": str(current + 1), "status": "in_progress"}
            # Probe each operation on its own copy at exactly the same point.
            for label, patch in (("gap", finish), ("overlap", start)):
                trial = TodoStore()
                trial.restore(store.list())
                outcome = await TodoWriteTool(trial).invoke({"action": "update", "todos": [patch]})
                counts[f"{label}_accepted"] += outcome.success
                if not outcome.success and trial.list() != store.list():
                    raise AssertionError("A rejected update changed the list")
            result = await writer.invoke({"action": "update", "todos": [finish, start]})
            if not result.success:
                raise ValueError(result.error)
            counts["paired_transitions"] += 1
        result = await writer.invoke({"action": "update", "todos": [
            {"id": str(len(steps)), "status": "completed"}
        ]})
        counts["finished"] += result.success and result.raw_output["summary"]["completed"] == len(steps)
    print(json.dumps(counts))


def build_agent(llm, workspace, log, suffix):
    cfg = Config(llm=llm, agent=AgentConfig(workspace_dir=str(workspace)), tools=ToolsConfig(
        enable_bash=False, enable_skills=False,
        enable_sub_agent=False, enable_todo=True,
    ))
    tools = []
    add_workspace_tools(tools, cfg, workspace, allow_full_access=False, session_mode="general",
                        output=lambda _: None)
    names = {"read_file", "write_file", "append_file", "todo_read", "todo_write"}
    tools = [tool for tool in tools if tool.name in names]
    assert names == {tool.name for tool in tools}
    prompt = build_session_prompt(
        cfg, (Config.get_bundled_config_dir() / "system_prompt.md").read_text(encoding="utf-8"),
        workspace=workspace, session_mode="general", sandbox_mode=False,
        available_tools=frozenset(names), prompt_suffix=suffix,
    )
    client = LLMClient(
        api_key=llm.api_key, provider=LLMProvider(llm.provider), api_base=llm.api_base,
        auth_file="" if (llm.api_base or "").rstrip("/") == SENSENOVA_DIRECT else llm.auth_file,
        model=request_model(llm), timeout=180, max_output_tokens=8192,
        retry_config=RetryConfig(single_attempt=True),
    )
    return Agent(llm_client=client, system_prompt=prompt, tools=tools, max_steps=16,
                 workspace_dir=str(workspace), session_log=log, tool_interface_version=2,
                 deferred_mcp_loading_enabled=False, thinking_enabled=False)


async def run_case(root, llm, name, example, mode):
    directory = root / name
    workspace = directory / "outputs"
    workspace.mkdir(parents=True)
    log = SessionLog.create(directory / "sessions", session_id="eval", cwd=workspace)
    suffix = None
    if mode == "guided":
        suffix = (
            "本轮请使用 todo_write 跟踪工作。将理解需求、生成文件和回读验证分成至少三个独立步骤。"
            "先建表，再执行。每个阶段结束时及时更新清单。请完成原始交付要求。"
        )
    start = time.monotonic()
    row = dict(case=name, mode=mode, model=llm.model, steps=0, tokens=0,
               request_model=request_model(llm), calls=[], writes=[], errors=[], stop=None)
    try:
        agent = build_agent(llm, workspace, log, suffix)
        await agent.aadd_user_message(example["prompt"])
        async for event in agent.run_events():
            if isinstance(event, LLMOutputEvent):
                row["steps"] += 1
                row["tokens"] += (event.usage or {}).get("total_tokens", 0)
            elif isinstance(event, ToolCallStart):
                row["calls"].append(event.tool_name)
            elif isinstance(event, ToolCallResult):
                if event.tool_name == "todo_write":
                    data = event.raw_output or {}
                    row["writes"].append({
                        "step": row["steps"], "ok": event.success,
                        "result": data.get("summary") if event.success else (event.error or "")[:180],
                    })
                elif not event.success:
                    row["errors"].append(event.tool_name)
            elif isinstance(event, ErrorEvent):
                row["errors"].append(event.error_code or "agent_error")
            elif isinstance(event, DoneEvent):
                row["stop"] = event.stop_reason
                (directory / "final.txt").write_text(event.final_content or "", encoding="utf-8")
        state = await agent.tools["todo_read"].invoke({})
        row["end"] = state.raw_output["summary"]
    finally:
        log.close()
    row["seconds"] = round(time.monotonic() - start, 2)
    row["files"] = sum(1 for p in workspace.rglob("*." + CASES[name][1]) if p.is_file())
    (directory / "metrics.json").write_text(json.dumps(row, ensure_ascii=False, indent=2))
    print(json.dumps(row, ensure_ascii=False), flush=True)
    return row


async def main(args):
    catalog = examples(args.catalog)
    if args.mode == "replay":
        return await replay(catalog)
    if not args.config:
        raise ValueError("For live runs, supply --config for an authorized SenseNova API endpoint.")
    llm = Config.from_yaml(args.config).llm
    if not llm.model.lower().startswith(("sensenova-", "sn-sensenova-")):
        raise ValueError("Select a SenseNova configuration.")
    root = Path(tempfile.mkdtemp(prefix="box-todo-eval-"))
    print(root, flush=True)
    for name in args.cases:
        sample = catalog[CASES[name][0]]
        if sample["cases"] or sample["capabilities"] or sample["externalUrls"]:
            raise ValueError(f"{name} now requires additional resources")
        row = await asyncio.wait_for(run_case(root, llm, name, sample, args.mode), timeout=480)
        if row["stop"] != "end_turn" or 200109 in row["errors"]:
            raise RuntimeError("Incomplete model turn. Review metrics before starting another run.")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--mode", choices=("replay", "natural", "guided"), default="replay")
    parser.add_argument("--cases", nargs="+", choices=list(CASES), default=list(CASES))
    asyncio.run(main(parser.parse_args()))
